#!/usr/bin/env python3
"""
scripts/validate_phase4.py
Gate da Fase 4 (parte de SOFTWARE), em MOCK — começa pela POSE DO AURORA.

Prova, sem Aurora e sem robô, o desenho decidido com o professor em 29/09/2026
(fim de docs/FASE4_ARQUITETURA_FROTA.md):

  1. as seis regras que dizem quando a pose VALE (sensors/pose_source.py);
  2. a thread do Aurora e a PARTIDA (zerar → carregar → relocalizar → fita)
     contra um Aurora de mentira que erra de todos os jeitos que já vimos:
     status velho, relocalização no lugar errado, robô que anda no meio,
     mapa trocado, rastreio perdido, cabo puxado;
  3. o robô SEM Aurora fica exatamente como era;
  4. o gravador de varreduras ganha a pose sem mudar o resto;
  5. a rota da partida exige login, e a telemetria leva a pose;
  6. os scripts de bancada se recusam a ser um segundo cliente.

A parte FÍSICA (pose no dashboard, empurrão de 3 m, desligar o Aurora, 1 h
ligado com o cabo puxado) é da bancada.
"""

import json
import logging
import math
import os
import sys
import tempfile
import threading
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

os.environ["FROTA_MOCK"] = "1"
os.environ["FROTA_WEB_AUTH"] = "1"
os.environ["FROTA_WEB_USER"] = "operador"
_SENHA = "senha-do-harness-fase4"
from werkzeug.security import generate_password_hash   # noqa: E402
os.environ["FROTA_WEB_PASSWORD_HASH"] = generate_password_hash(_SENHA)

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import config.settings as S                                   # noqa: E402
from sensors.pose_source import (Pose, PoseValidator,         # noqa: E402
                                 NullPoseSource, normaliza_graus)
from sensors.aurora_pose import (AuroraPose, sha256_arquivo,   # noqa: E402
                                 ST_INICIALIZADO, ST_MAPA_CARREGADO,
                                 ST_RELOC_OK, ST_RELOC_FALHOU,
                                 ST_TRACKING_PERDIDO, ST_TRACKING_RECUPERADO,
                                 ST_MAPA_ZERADO)
from sensors.scan_recorder import ScanRecorder                # noqa: E402

_USE_COLOR = sys.stdout.isatty() and os.name != "nt"
GREEN = "\033[92m" if _USE_COLOR else ""
RED   = "\033[91m" if _USE_COLOR else ""
BOLD  = "\033[1m"  if _USE_COLOR else ""
RESET = "\033[0m"  if _USE_COLOR else ""

_results = []


def check(name: str, ok: bool, detail: str = ""):
    _results.append((name, bool(ok), detail))
    marca = f"{GREEN}[PASS]{RESET}" if ok else f"{RED}[FALHA]{RESET}"
    print(f"  {marca} {name}" + (f"  — {detail}" if detail else ""))


def section(titulo: str):
    print(f"\n{BOLD}{titulo}{RESET}")


FX, FY, FR = S.AURORA_FITA


class Relogio:
    """Relógio de mentira: o harness avança o tempo sem esperar."""
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def anda(self, s):
        self.t += s


def validador(clock):
    return PoseValidator(
        fita=S.AURORA_FITA, fita_tol_m=S.AURORA_FITA_TOL_M,
        fita_tol_deg=S.AURORA_FITA_TOL_DEG, max_idade_s=S.POSE_MAX_IDADE_S,
        salto_m=S.POSE_SALTO_M, salto_deg=S.POSE_SALTO_DEG,
        estavel_s=S.POSE_ESTAVEL_S, aquecimento_s=S.POSE_AQUECIMENTO_S,
        clock=clock)


# ─────────────────────────────────────────────
def test_regras():
    section("1. As regras — quando a pose VALE (relógio de mentira)")
    c = Relogio()
    v = validador(c)

    check("Antes de conectar: não vale ('desconectado')",
          v.avaliar()[1] == "desconectado")

    v.on_conectou()
    v.on_pose(Pose(0.0, 0.0, 0.0, c()))          # o (0,0,0) do 1º segundo
    check("Regra 5: no 1º segundo após conectar não vale ('aquecendo')",
          v.avaliar()[0] is None and "aquecendo" in v.avaliar()[1])
    check("Regra 5: a leitura do 1º segundo nem entra (não vira 'última')",
          v.ultima() is None)

    c.anda(1.1)
    v.on_pose(Pose(FX, FY, FR, c()))
    check("Regra 1: conectado e lendo, mas sem a partida → não vale",
          v.avaliar()[0] is None and "fita" in v.avaliar()[1],
          v.avaliar()[1])

    ok, msg = v.on_localizou(Pose(FX + 0.20, FY, FR, c()))
    check("Regra 2: relocalizou a 20 cm da fita → RECUSADO",
          not ok and "fora da fita" in msg, msg)
    ok, msg = v.on_localizou(Pose(FX, FY, FR + 6.0, c()))
    check("Regra 2: relocalizou 6° torto → RECUSADO", not ok, msg)
    ok, msg = v.on_localizou(Pose(FX + 0.10, FY - 0.05, FR - 4.0, c()))
    check("Regra 2: 11 cm e 4° da fita → aceito (dentro de 15 cm / 5°)", ok, msg)
    check("Depois da partida certa, a pose vale", v.avaliar()[0] is not None)

    # Regra 2 perto de ±180°: a diferença tem que dar a volta certa.
    v2 = validador(c)
    v2.fita = (0.0, 0.0, 179.0)
    v2.on_conectou()
    c.anda(1.1)
    check("Regra 2: fita a 179° e pose a −178° são 3° (dá a volta no 180)",
          v2.on_localizou(Pose(0.0, 0.0, -178.0, c()))[0])

    # O relógio andou no sub-teste acima: uma leitura nova antes da regra 3.
    v.on_pose(Pose(FX + 0.10, FY - 0.05, FR - 4.0, c()))
    c.anda(0.25)
    check("Regra 3: leitura de 0,25 s vale no assistivo (0,5 s)",
          v.avaliar()[0] is not None)
    check("Regra 3: a mesma leitura vale na missão (0,3 s)",
          v.avaliar(S.POSE_MAX_IDADE_MISSAO_S)[0] is not None)
    c.anda(0.1)
    check("Regra 3: leitura de 0,35 s NÃO vale na missão",
          v.avaliar(S.POSE_MAX_IDADE_MISSAO_S)[0] is None,
          v.avaliar(S.POSE_MAX_IDADE_MISSAO_S)[1])
    c.anda(0.2)
    check("Regra 3: leitura de 0,55 s NÃO vale nem no assistivo",
          v.avaliar()[0] is None and "velha" in v.avaliar()[1], v.avaliar()[1])

    # Movimento normal: 3 cm por leitura (30 cm/s a 10 Hz) não é salto.
    x = FX + 0.10
    for _ in range(20):
        c.anda(0.1)
        x += 0.03
        v.on_pose(Pose(x, FY, FR, c()))
    check("Regra 4: andar 3 cm por leitura (30 cm/s) não conta como salto",
          v.saltos == 0 and v.avaliar()[0] is not None)

    c.anda(0.1)
    v.on_pose(Pose(x + 0.30, FY, FR, c()))
    check("Regra 4: salto de 30 cm → não vale ('instável')",
          v.avaliar()[0] is None and "instável" in v.avaliar()[1])
    for _ in range(9):
        c.anda(0.1)
        v.on_pose(Pose(x + 0.30, FY, FR, c()))
    check("Regra 4: 0,9 s depois do salto ainda não vale",
          v.avaliar()[0] is None)
    c.anda(0.15)
    v.on_pose(Pose(x + 0.30, FY, FR, c()))
    check("Regra 4: 1 s estável depois do salto → volta a valer",
          v.avaliar()[0] is not None)

    c.anda(0.1)
    v.on_pose(Pose(x + 0.30, FY, FR + 16.0, c()))
    check("Regra 4: giro de 16° numa leitura também é salto",
          v.avaliar()[0] is None and v.saltos == 2)
    c.anda(1.1)
    v.on_pose(Pose(x + 0.30, FY, FR + 16.0, c()))

    v.on_pose(Pose(x + 0.30, FY, 179.5, c()))
    c.anda(1.1)
    v.on_pose(Pose(x + 0.30, FY, 179.5, c()))
    antes = v.saltos
    c.anda(0.1)
    v.on_pose(Pose(x + 0.30, FY, -179.5, c()))
    check("Regra 4: rumo de 179,5° para −179,5° é 1°, não salto",
          v.saltos == antes)

    v.on_tracking(False)
    check("Regra 6: rastreio perdido → não vale",
          v.avaliar()[0] is None and v.avaliar()[1] == "rastreio perdido")
    v.on_tracking(True)
    check("Regra 6: recuperou → ainda espera 1 s estável",
          v.avaliar()[0] is None)
    c.anda(1.05)
    v.on_pose(Pose(x + 0.30, FY, -179.5, c()))
    check("Regra 6: 1 s depois de recuperar → vale", v.avaliar()[0] is not None)

    v.on_desconectou()
    v.on_conectou()
    c.anda(1.1)
    v.on_pose(Pose(x + 0.30, FY, -179.5, c()))
    check("Reconectar ZERA a localização: precisa da fita de novo",
          v.avaliar()[0] is None and "fita" in v.avaliar()[1])

    check("normaliza_graus(190) = −170 e normaliza_graus(−190) = 170",
          abs(normaliza_graus(190) + 170) < 1e-9
          and abs(normaliza_graus(-190) - 170) < 1e-9)


# ─────────────────────────────────────────────
# O AURORA DE MENTIRA
# ─────────────────────────────────────────────
class Mundo:
    """O que o Aurora de mentira sabe e como ele vai errar."""
    def __init__(self):
        self.lock = threading.Lock()
        self.x, self.y, self.rumo = 3.0, 2.0, 10.0   # longe da fita
        self.pose_ts = 0
        # Status VELHO guardado: uma relocalização de "ontem". Não pode valer.
        self.status, self.status_ts = ST_RELOC_OK, 1
        self.vivo = True
        self.falha_conexao = False
        self.reloc_resultado = ST_RELOC_OK
        self.reloc_pose = (FX + 0.02, FY - 0.01, FR + 0.5)
        self.reloc_canal = 2          # canal próprio: 2 = SUCCEED (de "ontem")
        self.upload_ok = True
        # O caso de 29/09 10:29: logo depois do 11 (e do 13) chega outro
        # evento, e o Aurora só guarda o último.
        self.sobrescreve = False
        # 29/09 10:29 e 11:23: ao zerar vem 1 e 0 juntos, e OUTRO 0 logo
        # depois, que reinicializa o Aurora e apaga o mapa recém-carregado.
        self.init_instavel = False
        self.mapa_carregado = False
        self.reloc_falhas = 0          # quantas relocalizações falham antes de dar certo
        self.conexoes = 0
        # Diagnóstico da "pose velha" (01/10/2026): carimbo em ns de um Aurora
        # que gera pose a cada 20 ms; "congelada" = o Aurora para de gerar;
        # "atraso_status" = a próxima consulta do serviço demora (Pi ocupada).
        self.ts_ns = False
        self.congelada = False
        self.atraso_status = 0.0
        # Mapear pelo painel (02/10/2026): o mapa que o Aurora entrega no
        # download e uma pose que escorrega a cada leitura (medida que discorda).
        self.download_ok = True
        self.mapa_novo = b"MAPA-NOVO"
        self.deriva = 0.0
        # A1 (23/10/2026): os modos pedidos ao Aurora, em ordem
        self.modos = []
        # A2 (23/10/2026): a PRÓXIMA sessão aberta enxerga a pose deslocada
        # deste tanto (m) — uma sessão nova que discorda da velha.
        self.desvio_nova = 0.0
        self.modo_falha = False

    def evento(self, st):
        with self.lock:
            self.status, self.status_ts = st, self.status_ts + 1


class _Ctrl:
    def __init__(self, m):
        self.m = m

    def is_device_connection_alive(self):
        return self.m.vivo

    def require_map_reset(self, timeout_ms=10000):
        m = self.m
        m.mapa_carregado = False
        m.x, m.y, m.rumo = 0.0, 0.0, 0.0
        if m.init_instavel:
            m.evento(1)
            m.evento(ST_INICIALIZADO)

            def reinicializa():
                m.mapa_carregado = False
                m.evento(ST_INICIALIZADO)
            threading.Timer(0.15, reinicializa).start()
        else:
            m.evento(ST_MAPA_ZERADO)
            m.evento(ST_INICIALIZADO)
        return None

    def require_relocalization(self, timeout_ms=5000):
        # Como o SDK real: True = pedido ACEITO; o resultado vem pelo status.
        ok = (self.m.reloc_resultado == ST_RELOC_OK and self.m.mapa_carregado
              and self.m.reloc_falhas == 0)
        if self.m.reloc_falhas > 0:
            self.m.reloc_falhas -= 1
        if ok:
            self.m.x, self.m.y, self.m.rumo = self.m.reloc_pose
        self.m.reloc_canal = 2 if ok else 3
        self.m.evento(ST_RELOC_OK if ok else ST_RELOC_FALHOU)
        if self.m.sobrescreve:
            self.m.evento(6)          # MAP_UPDATED apaga o 13
        return True

    def get_last_relocalization_status(self, timeout_ms=1000):
        return self.m.reloc_canal

    def require_pure_localization_mode(self, timeout_ms=10000):
        if self.m.modo_falha:
            raise RuntimeError("Failed to enter pure localization mode")
        self.m.modos.append("localizacao")

    def require_mapping_mode(self, timeout_ms=10000):
        if self.m.modo_falha:
            raise RuntimeError("Failed to require mapping mode")
        self.m.modos.append("mapeamento")


class _Mapas:
    def __init__(self, m):
        self.m = m

    def upload_map(self, caminho, timeout_seconds=180):
        if not self.m.upload_ok:
            return False
        self.m.mapa_carregado = True
        self.m.evento(ST_MAPA_CARREGADO)
        if self.m.sobrescreve:
            self.m.evento(6)          # MAP_UPDATED apaga o 11
        return True

    def download_map(self, caminho, timeout_seconds=None, progress_callback=None):
        if not self.m.download_ok:
            return False
        with open(caminho, "wb") as f:
            f.write(self.m.mapa_novo)
        return True


class _Dados:
    def __init__(self, m, desvio=0.0):
        self.m = m
        self.desvio = desvio

    def get_current_pose(self, use_se3=False):
        with self.m.lock:
            if self.m.ts_ns:
                if not self.m.congelada:
                    self.m.pose_ts = int(time.monotonic() / 0.02) * 20_000_000
            else:
                self.m.pose_ts += 1
            self.m.x += self.m.deriva
            return ((self.m.x + self.desvio, self.m.y, 0.0),
                    (0.0, 0.0, math.radians(self.m.rumo)), self.m.pose_ts)

    def get_last_device_status(self):
        atraso, self.m.atraso_status = self.m.atraso_status, 0.0
        if atraso:
            time.sleep(atraso)
        with self.m.lock:
            return self.m.status, self.m.status_ts


class FakeSDK:
    def __init__(self, m):
        self.m = m
        self.controller = _Ctrl(m)
        self.map_manager = _Mapas(m)
        self.data_provider = _Dados(m, m.desvio_nova)

    def connect(self, connection_string=None):
        if self.m.falha_conexao:
            raise ConnectionError("Aurora desligado (de mentira)")
        self.m.conexoes += 1

    def disconnect(self):
        pass

    def release(self):
        pass


def esperar(cond, limite=5.0):
    fim = time.monotonic() + limite
    while time.monotonic() < fim:
        if cond():
            return True
        time.sleep(0.01)
    return False


def fonte(mundo, mapa, sha, fita=None, **kw):
    v = PoseValidator(
        fita=fita or S.AURORA_FITA, fita_tol_m=S.AURORA_FITA_TOL_M,
        fita_tol_deg=S.AURORA_FITA_TOL_DEG, max_idade_s=S.POSE_MAX_IDADE_S,
        salto_m=S.POSE_SALTO_M, salto_deg=S.POSE_SALTO_DEG,
        estavel_s=0.3, aquecimento_s=0.1)
    cfg = dict(ip="192.168.11.1", mapa=mapa, mapa_sha256=sha, validator=v,
               poll_s=0.01, backoff_s=(0.05,), partida_limite_s=1.0,
               espera_zerar_s=0.05, espera_mapa_s=0.05, mediana_s=0.1,
               status_mapa_s=0.3, quieto_s=0.3,
               sdk_factory=lambda: FakeSDK(mundo))
    cfg.update(kw)
    return AuroraPose(**cfg)


def fim_da_partida(a):
    return esperar(lambda: a.partida["passo"] is None
                   and a.partida["resultado"] is not None)


def test_aurora():
    section("2. A thread do Aurora e a PARTIDA (Aurora de mentira)")
    tmp = tempfile.mkdtemp(prefix="fase4_")
    mapa = os.path.join(tmp, "mapa.stcm")
    with open(mapa, "wb") as f:
        f.write(b"mapa de mentira")
    sha = sha256_arquivo(mapa)

    m = Mundo()
    a = fonte(m, mapa, sha)
    a.start()
    parado = {"v": True}
    parado_fn = lambda: parado["v"]      # noqa: E731
    try:
        check("Conecta sozinho", esperar(lambda: a.health()["conectado"]))
        time.sleep(0.2)
        h = a.health()
        check("Um status 13 VELHO, de antes de conectar, não valida a pose",
              not h["valida"] and "fita" in h["motivo"], h["motivo"])

        parado["v"] = False
        ok, msg = a.pedir_partida(parado_fn)
        check("Partida com o robô andando → recusada", not ok, msg)
        parado["v"] = True

        ok, msg = a.pedir_partida(parado_fn)
        ok2, msg2 = a.pedir_partida(parado_fn)
        check("Partida parado → aceita; um 2º pedido junto → recusado",
              ok and not ok2, f"{msg} / {msg2}")
        check("Partida termina VERDE", fim_da_partida(a)
              and a.partida["resultado"].startswith("ok"), a.partida["resultado"])
        check("Depois da partida a pose vale e fica na fita",
              esperar(lambda: a.health()["valida"])
              and abs(a.health()["x_cm"] - (FX + 0.02) * 100) < 1.0,
              f"x={a.health()['x_cm']} cm")
        check("pose_valida() entrega a Pose, e com 0,3 s (missão) também",
              a.pose_valida() is not None
              and a.pose_valida(S.POSE_MAX_IDADE_MISSAO_S) is not None)
        check("A1 (23/10): a partida deixa o Aurora no modo SÓ LOCALIZAÇÃO "
              "(não acrescenta pontos ao mapa enquanto anda)",
              m.modos == ["localizacao"] and a.health()["modo_aurora"] == "localizacao",
              f"{m.modos} {a.health()['modo_aurora']}")

        m.evento(ST_TRACKING_PERDIDO)
        check("Status 4 (rastreio perdido) → não vale",
              esperar(lambda: a.motivo() == "rastreio perdido"))
        m.evento(ST_TRACKING_RECUPERADO)
        check("Status 5 (recuperado) → volta a valer depois de estável",
              esperar(lambda: a.health()["valida"], 2.0))

        m.evento(ST_MAPA_ZERADO)
        check("Alguém zerou o mapa do Aurora fora da partida → não vale",
              esperar(lambda: "saiu do mapa" in a.motivo()), a.motivo())

        m.reloc_pose = (FX + 0.40, FY, FR)
        a.pedir_partida(parado_fn)
        check("Relocalizou a 40 cm da fita → partida FALHA e a pose não vale",
              fim_da_partida(a) and "fora da fita" in a.partida["resultado"]
              and not a.health()["valida"], a.partida["resultado"])
        m.reloc_pose = (FX, FY, FR)

        m.reloc_resultado = ST_RELOC_FALHOU
        a.pedir_partida(parado_fn)
        check("Relocalização falha sempre (status 14) → FALHA depois de 2 tentativas",
              fim_da_partida(a) and "14" in a.partida["resultado"],
              a.partida["resultado"])
        m.reloc_resultado = ST_RELOC_OK

        m.upload_ok = False
        a.pedir_partida(parado_fn)
        check("Upload do mapa devolve False → partida FALHA",
              fim_da_partida(a) and "recusou" in a.partida["resultado"],
              a.partida["resultado"])
        m.upload_ok = True

        # 11 nunca visto: não segue às cegas (a 1ª correção de 29/09 seguia).
        m.sobrescreve = True
        a.pedir_partida(parado_fn)
        check("Sem o status 11 ('mapa carregado') → FALHA, não segue às cegas",
              fim_da_partida(a) and "11" in a.partida["resultado"],
              a.partida["resultado"])
        m.sobrescreve = False

        m.modo_falha = True
        a.pedir_partida(parado_fn)
        check("A1: o Aurora recusa o modo só localização → a partida segue VERDE "
              "(como antes de 23/10), com o modo desconhecido",
              fim_da_partida(a) and a.partida["resultado"].startswith("ok")
              and a.health()["modo_aurora"] is None, a.partida["resultado"])
        m.modo_falha = False

        # 29/09 11:23: 1 e 0 juntos ao zerar, e outro 0 depois que apaga o mapa.
        m.init_instavel = True
        a.pedir_partida(parado_fn)
        check("Aurora reinicializa depois de zerar (o caso das 11:23) → espera "
              "sossegar e dá VERDE", fim_da_partida(a)
              and a.partida["resultado"].startswith("ok"), a.partida["resultado"])
        m.init_instavel = False

        m.reloc_falhas = 1
        a.pedir_partida(parado_fn)
        check("Falha do Aurora na 1ª tentativa → repete sozinho e dá VERDE na 2ª",
              fim_da_partida(a) and a.partida["resultado"].startswith("ok")
              and "2ª" in a.partida["resultado"], a.partida["resultado"])

        # Robô empurrado no meio da sequência.
        chamadas = {"n": 0}

        def anda_no_meio():
            chamadas["n"] += 1
            return chamadas["n"] < 4
        a.pedir_partida(anda_no_meio)
        check("Robô andou no meio da partida → ABORTADA, sem repetir sozinho",
              fim_da_partida(a) and "andou" in a.partida["resultado"]
              and "tentativa" not in a.partida["resultado"],
              a.partida["resultado"])

        a.pedir_partida(parado_fn)
        check("Depois de tudo isso, uma partida certa volta a dar VERDE",
              fim_da_partida(a) and a.partida["resultado"].startswith("ok")
              and esperar(lambda: a.health()["valida"]))

        # Cabo puxado.
        m.vivo = False
        check("Cabo puxado → desconecta e a pose não vale",
              esperar(lambda: not a.health()["conectado"])
              and not a.health()["valida"])
        m.vivo = True
        check("Cabo de volta → reconecta sozinho",
              esperar(lambda: a.health()["conectado"], 3.0))
        time.sleep(0.2)
        check("...mas a pose NÃO volta a valer sem a fita",
              not a.health()["valida"] and "fita" in a.motivo(), a.motivo())
        check("A reconexão aparece na telemetria", a.health()["reconexoes"] >= 1)

        h = a.health()
        chaves = {"fonte", "conectado", "valida", "motivo", "x_cm", "y_cm",
                  "rumo_deg", "idade_s", "partida"}
        check("health() tem os campos da decisão 7", chaves <= set(h),
              ", ".join(sorted(chaves - set(h))))
        json.dumps(h)
        check("health() vira JSON (vai para /api/status e para a Torre)", True)
    finally:
        t0 = time.monotonic()
        a.stop()
        check("stop() encerra a thread rápido", time.monotonic() - t0 < 1.0)

    # Mapa com outro sha.
    m2 = Mundo()
    b = fonte(m2, mapa, "0" * 64)
    b.start()
    try:
        esperar(lambda: b.health()["conectado"])
        b.pedir_partida(lambda: True)
        check("Mapa com sha diferente do combinado → partida RECUSADA",
              fim_da_partida(b) and "sha" in b.partida["resultado"],
              b.partida["resultado"])
        check("...e o Aurora nem foi zerado",
              m2.status == ST_RELOC_OK and m2.status_ts == 1)
    finally:
        b.stop()

    # Aurora desligado desde o início.
    m3 = Mundo()
    m3.falha_conexao = True
    c = fonte(m3, mapa, sha)
    c.start()
    try:
        time.sleep(0.3)
        h = c.health()
        check("Aurora desligado: o módulo não trava, só diz 'desconectado'",
              not h["conectado"] and h["motivo"] == "desconectado"
              and h["reconexoes"] >= 2)
        ok, msg = c.pedir_partida(lambda: True)
        check("Aurora desligado: a partida é recusada com o motivo",
              not ok and "desconectado" in msg, msg)
    finally:
        c.stop()


# ─────────────────────────────────────────────
def test_sem_aurora():
    section("3. Robô SEM Aurora (todos, menos o robô 1)")
    n = NullPoseSource()
    h = n.health()
    check("Sem fonte: pose_valida() é None e o motivo é 'sem fonte de pose'",
          n.pose_valida() is None and h["motivo"] == "sem fonte de pose"
          and h["fonte"] is None)
    check("Só o robô 1 tem Aurora (AURORA_ROBOTS)", tuple(S.AURORA_ROBOTS) == (1,))
    src = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("main.py usa NullPoseSource fora de AURORA_ROBOTS (não conecta, não alarma)",
          "args.robot_id in AURORA_ROBOTS" in src and "NullPoseSource()" in src)


# ─────────────────────────────────────────────
def test_gravador():
    section("4. O gravador de varreduras ganha a pose")
    tmp = tempfile.mkdtemp(prefix="fase4_rec_")
    atual = {"p": Pose(1.234, -0.5, 90.0, time.monotonic())}
    rec = ScanRecorder(tmp, period_s=0.0, pose_fn=lambda: atual["p"])
    scan = [(15, 10.0, 1500.0), (15, 20.0, 1600.0)]
    rec.offer(scan)
    atual["p"] = None
    rec.offer(scan)
    reg1 = rec._q.get_nowait()
    reg2 = rec._q.get_nowait()
    check("Pose válida → \"pose\": [x_cm, y_cm, rumo, idade]",
          reg1["pose"][:3] == [123.4, -50.0, 90.0]
          and 0 <= reg1["pose"][3] < 1.0, str(reg1["pose"]))
    check("Pose inválida → \"pose\": null", reg2["pose"] is None)
    check("O resto da linha não mudou (t, yaw, mov, p)",
          {"t", "yaw", "mov", "p"} <= set(reg1) and len(reg1["p"]) == 2)

    def explode():
        raise RuntimeError("fonte quebrada")
    rec2 = ScanRecorder(tmp, period_s=0.0, pose_fn=explode)
    check("Fonte de pose quebrada não derruba o gravador (pose = null)",
          rec2.offer(scan) and rec2._q.get_nowait()["pose"] is None)
    rec3 = ScanRecorder(tmp, period_s=0.0)
    rec3.offer(scan)
    check("Sem pose_fn (robô sem Aurora) → \"pose\": null",
          rec3._q.get_nowait()["pose"] is None)

    # 01/10/2026: a volta do LASER do Aurora (1,45 m) entra como "a145".
    laser = {"v": {"t": time.monotonic(), "ts": 111, "dyaw": 0.01, "kf": 7,
                   "pose": [1.0, 2.0, 1.45, 30.0], "p": [[9000, 2500, 40]]}}
    rec4 = ScanRecorder(tmp, period_s=0.0, laser_fn=lambda: laser["v"])
    rec4.offer(scan)
    r1 = rec4._q.get_nowait()
    rec4.offer(scan)
    r2 = rec4._q.get_nowait()
    laser["v"] = dict(laser["v"], ts=112, t=time.monotonic() - 5.0)
    rec4.offer(scan)
    r3 = rec4._q.get_nowait()
    check("Laser do Aurora novo e fresco → \"a145\" com ts, pose, pontos e idade",
          "a145" in r1 and r1["a145"]["ts"] == 111 and r1["a145"]["p"] == [[9000, 2500, 40]]
          and r1["a145"]["pose"] == [1.0, 2.0, 1.45, 30.0] and 0 <= r1["a145"]["idade_s"] < 1,
          str(r1.get("a145")))
    check("A mesma volta não é gravada duas vezes; volta velha (> 2 s) não entra",
          "a145" not in r2 and "a145" not in r3)

    def laser_quebrado():
        raise RuntimeError("SDK quebrado")
    rec5 = ScanRecorder(tmp, period_s=0.0, laser_fn=laser_quebrado)
    ok5 = rec5.offer(scan)
    r5 = rec5._q.get_nowait()
    check("Laser quebrado não derruba o gravador (linha do C1 sai, sem \"a145\")",
          ok5 and "a145" not in r5 and len(r5["p"]) == 2)
    check("Sem laser_fn (robô sem Aurora) → linha sem \"a145\"", "a145" not in reg1)


def test_laser_aurora():
    section("4b. O laser do Aurora (1,45 m) é lido sem afetar a pose")
    from types import SimpleNamespace as NS
    tmp = tempfile.mkdtemp(prefix="fase4_laser_")
    mapa = os.path.join(tmp, "mapa.stcm")
    with open(mapa, "wb") as f:
        f.write(b"mapa de mentira")
    sha = sha256_arquivo(mapa)

    chamadas = {"n": 0}
    yaw = math.radians(90.0)
    def laser_ok(sdk, max_pontos):
        chamadas["n"] += 1
        info = NS(timestamp_ns=1000 + chamadas["n"], dyaw=0.002, binded_kf_id=5)
        pontos = [NS(dist=2.5, angle=math.radians(45.0), quality=50),
                  NS(dist=1.0, angle=math.radians(-90.0), quality=0),   # inválido
                  NS(dist=0.0, angle=0.0, quality=30)]                   # sem retorno
        pose = NS(translation=NS(x=1.5, y=-0.5, z=1.45),
                  quaternion=NS(x=0.0, y=0.0, z=math.sin(yaw / 2), w=math.cos(yaw / 2)))
        return info, pontos, pose

    m = Mundo()
    a = fonte(m, mapa, sha, laser_periodo_s=0.05, laser_fn=laser_ok)
    a.start()
    try:
        esperar(lambda: a.ultimo_laser() is not None)
        lz = a.ultimo_laser()
        check("Laser lido: ângulo em centigraus, distância em mm, só pontos válidos",
              lz is not None and lz["p"] == [[4500, 2500, 50]], str(lz and lz["p"]))
        check("Pose da varredura: x, y, z do Aurora e rumo do quaternion (90°)",
              lz is not None and lz["pose"] == [1.5, -0.5, 1.45, 90.0], str(lz and lz["pose"]))
        n1 = chamadas["n"]
        time.sleep(0.3)
        n2 = chamadas["n"]
        check("Respeita o período (0,05 s → ~6 leituras em 0,3 s, não 30)",
              1 <= n2 - n1 <= 12, f"{n2 - n1} leituras")
    finally:
        a.stop()

    def laser_explode(sdk, max_pontos):
        raise RuntimeError("peek falhou")
    m2 = Mundo()
    b = fonte(m2, mapa, sha, laser_periodo_s=0.01, laser_fn=laser_explode)
    b.start()
    try:
        esperar(lambda: b.laser_erros >= 3)
        ts0 = m2.pose_ts
        time.sleep(0.1)
        check("Laser quebrado: conexão segue, poses continuam chegando, erro contado",
              b.health()["conectado"] and m2.pose_ts > ts0 and b.laser_erros >= 3
              and b.ultimo_laser() is None and b.reconexoes == 0,
              f"erros {b.laser_erros}, reconexões {b.reconexoes}")
    finally:
        b.stop()

    m3 = Mundo()
    c = fonte(m3, mapa, sha, laser_fn=laser_ok)     # período padrão = 0 (desligado)
    antes = chamadas["n"]
    c.start()
    try:
        esperar(lambda: c.health()["conectado"])
        time.sleep(0.1)
        check("Período 0 (robôs sem a gravação): o laser nunca é pedido",
              chamadas["n"] == antes)
    finally:
        c.stop()
    src = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("main.py liga o laser pelo settings e o entrega ao gravador",
          "laser_periodo_s=AURORA_LASER_GRAVAR_S" in src
          and 'laser_fn=getattr(pose_source, "ultimo_laser", None)' in src
          # 0 ou 1 s: desligado nas missões (01/10 à tarde) e ligado só no
          # corredor (01/10 à noite). Qualquer outro valor é engano.
          and S.AURORA_LASER_GRAVAR_S in (0, 1.0))


# ─────────────────────────────────────────────
class _FonteStub:
    fonte = "aurora"

    def __init__(self):
        self.pedidos = 0

    def pedir_partida(self, parado_fn):
        self.pedidos += 1
        return (True, "partida iniciada") if parado_fn() else \
               (False, "o robô precisa estar parado")

    def health(self):
        return {"fonte": "aurora", "valida": False, "motivo": "teste"}


def test_silencio_da_pose():
    section("4c. Silêncio da pose: de quem é o atraso (diagnóstico de 01/10)")
    import logging
    tmp = tempfile.mkdtemp(prefix="fase4_silencio_")
    mapa = os.path.join(tmp, "mapa.stcm")
    with open(mapa, "wb") as f:
        f.write(b"mapa de mentira")
    sha = sha256_arquivo(mapa)
    msgs = []

    class _H(logging.Handler):
        def emit(self, r):
            msgs.append(r.getMessage())
    h = _H()
    lg = logging.getLogger("sensors.aurora_pose")
    nivel = lg.level
    lg.setLevel(logging.INFO)          # o resumo é INFO
    lg.addHandler(h)
    m = Mundo()
    m.ts_ns = True
    a = None
    try:
        a = fonte(m, mapa, sha, diag_aviso_s=0.2, diag_periodo_s=0.5)
        a.start()
        esperar(lambda: a.health()["conectado"])
        time.sleep(0.3)
        check("Sem silêncio, nada é apontado", a.health().get("silencio") is None,
              str(a.health().get("silencio")))
        mz = Mundo()
        mz.ts_ns = True
        mz.congelada = True        # 18:49 de 01/10: ao conectar veio carimbo 0
        b0 = fonte(mz, mapa, sha, diag_aviso_s=5.0, diag_periodo_s=0.4)
        b0.start()
        try:
            esperar(lambda: b0.health()["conectado"])
            time.sleep(0.1)
            mz.congelada = False
            time.sleep(0.6)
        finally:
            b0.stop()
        import re
        resumos = [x for x in msgs if "poses novas" in x]
        aparelho = [int(v) for x in resumos for v in re.findall(r"relógio do Aurora (\d+) ms", x)]
        check("Carimbo 0 logo ao conectar não vira intervalo absurdo no relógio do Aurora",
              bool(aparelho) and max(aparelho) < 1000, str(resumos[-1:]))
        msgs.clear()
        m.congelada = True
        time.sleep(0.4)
        m.congelada = False
        esperar(lambda: a.health().get("silencio") is not None, 1.0)
        s1 = a.health().get("silencio") or {}
        check("Aurora parado 0,4 s com consultas em dia → culpa do AURORA",
              s1.get("lado", "").startswith("Aurora") and s1.get("silencio_ms", 0) >= 350
              and s1.get("maior_consulta_ms", 999) < 100 and (s1.get("aparelho_ms") or 0) >= 350,
              str(s1))
        time.sleep(0.1)
        m.atraso_status = 0.4
        esperar(lambda: (a.health().get("silencio") or {}).get("lado", "").startswith("serviço"), 1.5)
        s2 = a.health().get("silencio") or {}
        check("Consulta presa 0,4 s → culpa do SERVIÇO",
              s2.get("lado", "").startswith("serviço") and s2.get("maior_consulta_ms", 0) >= 350,
              str(s2))
        check("O silêncio vira aviso no log, com os dois relógios",
              any("sem pose nova" in x and "relógio do Aurora" in x for x in msgs), str(msgs[-3:]))
        time.sleep(0.6)
        check("Resumo periódico no log: consultas, poses novas e silêncios",
              any("consultas" in x and "poses novas" in x and "silêncios" in x for x in msgs),
              str([x for x in msgs if "consultas" in x][-1:]))
        check("Só observa: a conexão segue e nenhuma reconexão foi feita",
              a.health()["conectado"] and a.reconexoes == 0, str(a.health()))
    except Exception as e:
        check("Diagnóstico do silêncio existe (fonte aceita diag_*, health tem 'silencio')",
              False, repr(e))
    finally:
        if a is not None:
            a.stop()
        lg.removeHandler(h)
        lg.setLevel(nivel)


def test_renovar_sessao():
    section("4d. Renovar a sessão do SDK sem buraco na pose (A2, 23/10)")
    import logging
    tmp = tempfile.mkdtemp(prefix="fase4_renova_")
    mapa = os.path.join(tmp, "mapa.stcm")
    with open(mapa, "wb") as f:
        f.write(b"mapa de mentira")
    sha = sha256_arquivo(mapa)
    msgs = []

    class _H(logging.Handler):
        def emit(self, r):
            msgs.append(r.getMessage())
    h = _H()
    lg = logging.getLogger("sensors.aurora_pose")
    nivel = lg.level
    lg.setLevel(logging.INFO)
    lg.addHandler(h)
    m = Mundo()
    m.ts_ns = True                        # carimbo do Aurora: o mesmo nas duas sessões
    a = fonte(m, mapa, sha, renovar_s=0.3, renovar_limite_s=1.0)
    parado_fn = lambda: True              # noqa: E731
    try:
        a.start()
        esperar(lambda: a.health()["conectado"])
        a.pedir_partida(parado_fn)
        check("Partida VERDE antes de renovar", fim_da_partida(a)
              and a.partida["resultado"].startswith("ok"), a.partida["resultado"])
        esperar(lambda: a.health()["valida"], 2.0)
        con0, ren0 = m.conexoes, a.renovacoes
        invalida, idade_max = 0, 0.0
        fim = time.monotonic() + 1.6
        while time.monotonic() < fim:
            hh = a.health()
            invalida += not hh["valida"]
            idade_max = max(idade_max, hh["idade_s"] or 0.0)
            time.sleep(0.005)
        check("Renova a sessão sozinho (a cada renovar_s) e abre sessões novas de verdade",
              a.renovacoes - ren0 >= 3 and m.conexoes - con0 >= 3,
              f"{a.renovacoes - ren0} renovações, {m.conexoes - con0} conexões")
        check("Sem buraco: a pose vale o tempo todo e nunca envelhece (não pede novo Localizar)",
              invalida == 0 and idade_max < 0.2, f"inválida {invalida}x, idade máx {idade_max:.3f} s")
        check("health() mostra as renovações e a idade da sessão",
              (a.health().get("sessao") or {}).get("renovacoes") == a.renovacoes
              and (a.health()["sessao"]["idade_s"] or 0) < 0.5, str(a.health().get("sessao")))
        check("O log registra cada renovação (tempo e diferença de pose)",
              any("Sessão do SDK renovada" in x for x in msgs))

        # O desvio entra na sessão quando ela ABRE: liga logo depois de uma
        # renovação terminar (a próxima abre renovar_s depois). Ligado no meio
        # de uma, ela já tinha aberto sem desvio e era aceita (oscilou 28/10).
        r_ = a.renovacoes
        esperar(lambda: a.renovacoes > r_, 2.0)
        m.desvio_nova = 0.10                 # a sessão nova enxerga 10 cm ao lado
        ren1, fal1 = a.renovacoes, a.renovacoes_falhas
        x0 = a.health()["x_cm"]
        time.sleep(1.0)
        check("Sessão nova que DISCORDA da velha (10 cm) → recusada, fica a velha",
              a.renovacoes == ren1 and a.renovacoes_falhas > fal1
              and a.health()["valida"] and abs(a.health()["x_cm"] - x0) < 1.0
              and any("discorda" in x for x in msgs),
              f"falhas {a.renovacoes_falhas - fal1}, renovações {a.renovacoes - ren1}, "
              f"válida {a.health()['valida']}, x {x0} → {a.health()['x_cm']}")
        m.desvio_nova = 0.0

        m.falha_conexao = True               # a sessão nova não abre
        fal2 = a.renovacoes_falhas
        time.sleep(1.0)
        check("Sessão nova que NÃO ABRE → segue na velha, pose valendo",
              a.renovacoes_falhas > fal2 and a.health()["valida"] and a.health()["conectado"],
              f"falhas {a.renovacoes_falhas - fal2}")
        m.falha_conexao = False
        ren3 = a.renovacoes
        time.sleep(0.8)
        check("Depois das falhas, volta a renovar normalmente", a.renovacoes > ren3)
    finally:
        a.stop()
        lg.removeHandler(h)
        lg.setLevel(nivel)
    b = fonte(Mundo(), mapa, sha)
    check("Sem renovar_s (padrão da classe), não renova", b.renovar_s == 0)
    check("O serviço renova a cada 2 min (settings) e main.py passa o valor",
          S.AURORA_RENOVAR_SESSAO_S == 120.0
          and "renovar_s=AURORA_RENOVAR_SESSAO_S" in open(os.path.join(_ROOT, "main.py"),
                                                          encoding="utf-8").read())


def test_web():
    section("5. Dashboard: a partida exige login; a telemetria leva a pose")
    from core.motor_driver import MotorDriver
    from web.server import create_app
    stub = _FonteStub()
    state = {"robot_id": 1, "mode": "JOYSTICK", "pose": stub.health()}
    app = create_app(motors=MotorDriver(), state=state,
                     pose_source=stub, parado_fn=lambda: True)
    app.config["TESTING"] = True
    c = app.test_client()
    r = c.post("/api/aurora/partida")
    check("POST /api/aurora/partida sem login → 401 (não dispara nada)",
          r.status_code == 401 and stub.pedidos == 0, str(r.status_code))
    c.post("/login", data={"usuario": "operador", "senha": _SENHA})
    r = c.post("/api/aurora/partida")
    check("Com login → 200 e a partida é pedida",
          r.status_code == 200 and stub.pedidos == 1, str(r.status_code))
    t = c.get("/api/status").get_json()
    check("/api/status leva a pose", t.get("pose", {}).get("fonte") == "aurora")

    app2 = create_app(motors=MotorDriver(), state={"robot_id": 2},
                      pose_source=NullPoseSource(), parado_fn=lambda: True)
    c2 = app2.test_client()
    c2.post("/login", data={"usuario": "operador", "senha": _SENHA})
    r = c2.post("/api/aurora/partida")
    check("Robô sem Aurora → 400 'este robô não tem Aurora'",
          r.status_code == 400 and "Aurora" in r.get_json().get("error", ""))
    t = c2.get("/api/status").get_json()
    check("Robô sem Aurora: telemetria diz 'sem fonte de pose'",
          t.get("pose", {}).get("motivo") == "sem fonte de pose")
    rosto = app.test_client().get("/rosto/eventos", buffered=False)
    check("/rosto não recebe a pose (decisão 7)",
          b"pose" not in next(rosto.response, b"")[:2000])


# ─────────────────────────────────────────────
def test_loop():
    section("6. O loop de 50 Hz publica a pose, sem esperar ninguém")
    from core.control_loop import run_control_loop

    class _B:
        blocked_front = False
        def health(self): return {}

    class _H:
        yaw_deg, healthy, resets_total = 0.0, True, 0
        def get_yaw_error(self): return 0.0

    class _Bat:
        def get_status(self): return {}

    class _M:
        def stop(self): pass

    class _Lenta:
        """Uma fonte cuja health() demorasse travaria o loop — a real não
        demora porque só lê o último valor. Aqui ela é instantânea e conta."""
        n = 0
        def health(self):
            self.n += 1
            return {"fonte": "aurora", "valida": True}

    f = _Lenta()
    state = {"running": True, "mode": "JOYSTICK"}
    run_control_loop(state, motors=_M(), bumper=_B(), heading=_H(),
                     battery=_Bat(), pose=f, duration_s=0.3)
    check("state['pose'] é preenchido a cada ciclo",
          state.get("pose", {}).get("fonte") == "aurora" and f.n >= 10, f"{f.n} ciclos")
    src = open(os.path.join(_ROOT, "sensors", "aurora_pose.py"), encoding="utf-8").read()
    corpo_health = src.split("def health(self)")[1].split("def ")[0]
    check("health() do Aurora não chama o SDK (só lê o último valor)",
          "_sdk" not in corpo_health)
    corpo_start = src.split("def start(self)")[1].split("def ")[0]
    check("O SDK é importado em start(), antes do loop (import = 146 ms com o GIL)",
          "import slamtec_aurora_sdk" in corpo_start
          and corpo_start.find("import slamtec_aurora_sdk") < corpo_start.find("Thread("))


# ─────────────────────────────────────────────
def test_bancada():
    section("7. Um cliente só: os scripts de bancada se recusam")
    for nome in ("bancada_aurora.py", "aurora_carregar_mapa.py"):
        src = open(os.path.join(_HERE, nome), encoding="utf-8").read()
        i_guard = src.find("exigir_servico_parado()")
        i_sdk = src.find("AuroraSDK()")
        check(f"{nome} checa o serviço ANTES de abrir o SDK",
              0 < i_guard < i_sdk)
    from sensors import aurora_cliente_unico as acu
    orig = acu.servico_ativo
    acu.servico_ativo = lambda nome: True
    try:
        acu.exigir_servico_parado()
        check("Com o frota-robo ativo, o script sai", False)
    except SystemExit as e:
        check("Com o frota-robo ativo, o script sai com código 2", e.code == 2)
    finally:
        acu.servico_ativo = orig


# ─────────────────────────────────────────────
def test_config():
    section("8. Configuração coerente com as decisões")
    check("Missão exige pose mais fresca que o assistivo (0,3 < 0,5 s)",
          S.POSE_MAX_IDADE_MISSAO_S < S.POSE_MAX_IDADE_S)
    check("Salto de 25 cm está bem acima do que o robô anda por leitura",
          S.POSE_SALTO_M >= 5 * 0.30 * S.AURORA_POLL_S)
    check("Fita: 15 cm / 5°", S.AURORA_FITA_TOL_M == 0.15 and S.AURORA_FITA_TOL_DEG == 5.0)
    if os.path.isfile(S.AURORA_MAPA):
        check("O mapa em disco é o combinado (sha256)",
              sha256_arquivo(S.AURORA_MAPA) == S.AURORA_MAPA_SHA256)
    else:
        print("  (mapa ausente nesta máquina — conferência do sha fica para a Pi)")


# ─────────────────────────────────────────────
def test_nav():
    section("9. Áreas proibidas e POIs — o que o operador desenha")
    from slam.mapa_nav import NavStore, se_cruza, dist_ponto_poligono
    tmp = tempfile.mkdtemp(prefix="fase4_nav_")
    SHA = "a" * 64
    planta = os.path.join(tmp, "m_planta.json")
    with open(planta, "w", encoding="utf-8") as f:
        json.dump({"mapa_sha256": SHA, "res": 0.05, "min_x": -5.0, "max_y": 5.0,
                   "largura_px": 200, "altura_px": 200, "eixo_paredes_deg": 0.0,
                   "paredes": []}, f)
    c = Relogio()
    nav = NavStore(os.path.join(tmp, "nav"), SHA, 0.50, planta_json=planta, clock=c)

    def doc(areas=(), pois=()):
        return {"mapa_sha256": SHA, "areas": list(areas), "pois": list(pois)}
    mesa = {"id": "a1", "nome": "M1", "pontos": [[0, 0], [1.2, 0], [1.2, 0.8], [0, 0.8]]}

    check("Sem nada salvo: versão 0, listas vazias",
          nav.carregar()["versao"] == 0 and nav.carregar()["areas"] == [])
    check("Uma mesa retangular é aceita", nav.validar(doc([mesa])) == [])
    e = nav.validar(doc([{"id": "a2", "nome": "X", "pontos": [[0, 0], [1, 1]]}]))
    check("Área com 2 pontos → recusada (não fecha)", any("não fecha" in t for t in e), str(e))
    laco = {"id": "a3", "nome": "Laço", "pontos": [[0, 0], [1, 1], [1, 0], [0, 1]]}
    check("Área cujos lados se cruzam → recusada",
          any("cruzam" in t for t in nav.validar(doc([laco]))) and se_cruza(laco["pontos"]))
    mini = {"id": "a4", "nome": "Mini", "pontos": [[0, 0], [0.05, 0], [0.05, 0.05]]}
    check("Área menor que 10 × 10 cm → recusada",
          any("pequena" in t for t in nav.validar(doc([mini]))))
    fora = {"id": "a5", "nome": "Fora", "pontos": [[4, 4], [6, 4], [6, 6], [4, 6]]}
    check("Área que sai da planta → recusada",
          any("sai da planta" in t for t in nav.validar(doc([fora]))))
    dup = [mesa, dict(mesa, nome="M2")]
    check("Duas áreas com o mesmo id → recusado",
          any("repetido" in t for t in nav.validar(doc(dup))))
    outro = doc([mesa]); outro["mapa_sha256"] = "b" * 64
    check("Desenho feito para outro mapa → recusado",
          any("outro mapa" in t for t in nav.validar(outro)))
    poi_perto = {"nome": "mesa1", "x": 1.5, "y": 0.4}
    e = nav.validar(doc([mesa], [poi_perto]))
    check("POI a 30 cm da mesa (margem 50 cm) → recusado, com a distância",
          any("margem" in t and "30 cm" in t for t in e), str(e))
    check("POI a 60 cm da mesa → aceito",
          nav.validar(doc([mesa], [{"nome": "mesa1", "x": 1.8, "y": 0.4}])) == [])
    e = nav.validar(doc([], [{"nome": "A", "x": 0, "y": 0}, {"nome": "A", "x": 1, "y": 1}]))
    check("Dois POIs com o mesmo nome → recusado", any("repetido" in t for t in e))
    check("dist_ponto_poligono: dentro = 0, fora = distância à borda",
          dist_ponto_poligono((0.5, 0.4), mesa["pontos"]) == 0
          and abs(dist_ponto_poligono((2.2, 0.4), mesa["pontos"]) - 1.0) < 1e-9)

    ok, r = nav.salvar(doc([mesa], [{"nome": "fita", "x": -2.0, "y": -2.0, "rumo": 125.8}]),
                       "operador", 0)
    check("Salvar cria a versão 1, com quem e quando",
          ok and r["versao"] == 1 and r["quem"] == "operador" and r["quando"])
    ok2, r2 = nav.salvar(doc([mesa]), "operador", 0)
    check("Salvar em cima de uma versão velha → recusado (alguém salvou antes)",
          not ok2 and "recarregue" in r2[0], str(r2))
    ok3, r3 = nav.salvar(doc([mesa]), "operador", 1)
    hist = os.listdir(os.path.join(tmp, "nav", "historico"))
    check("A versão 2 guarda a 1 no histórico", ok3 and r3["versao"] == 2
          and "nav_v0001.json" in hist, str(hist))
    from slam.mapa_nav import limpar_pontos
    check("Pontos colados (clique duplo) são tirados ao salvar",
          limpar_pontos([[0, 0], [1, 0], [1.001, 0.001], [1, 1], [0, 1], [0.001, 0]])
          == [[0, 0], [1, 0], [1, 1], [0, 1]])
    ok4, r4 = nav.salvar(doc([laco]), "operador", 2)
    check("Salvar desenho inválido não muda nada no disco",
          not ok4 and nav.carregar()["versao"] == 2)

    ok, _ = nav.editar("inicio", "operador")
    check("Abrir a edição trava: editando() = True (a missão não começa)",
          ok and nav.editando())
    ok, msg = nav.editar("inicio", "outra pessoa")
    check("Uma 2ª pessoa não abre a edição ao mesmo tempo", not ok, msg)
    c.anda(61)
    check("Editor fechado sem avisar: a trava expira em 60 s", not nav.editando())
    nav.editar("inicio", "operador"); nav.editar("fim", "operador")
    check("Encerrar a edição libera a trava", not nav.editando())

    nav_outro = NavStore(os.path.join(tmp, "nav"), "c" * 64, 0.5, planta_json=planta)
    check("Arquivo de outro mapa é ignorado ao carregar (versão 0)",
          nav_outro.carregar()["versao"] == 0 and nav_outro.planta() is None)

    # Rotas
    from core.motor_driver import MotorDriver
    from web.server import create_app
    app = create_app(motors=MotorDriver(), state={"robot_id": 1}, nav=nav)
    cl = app.test_client()
    check("GET /mapa sem login → vai para o login",
          cl.get("/mapa").status_code in (301, 302))
    check("GET /api/nav sem login → 401", cl.get("/api/nav").status_code == 401)
    r = cl.post("/api/nav", json={"doc": doc([mesa]), "versao_base": 2})
    check("POST /api/nav sem login → 401 (não salva)",
          r.status_code == 401 and nav.carregar()["versao"] == 2)
    cl.post("/login", data={"usuario": "operador", "senha": _SENHA})
    d = cl.get("/api/nav").get_json()
    check("Com login, /api/nav traz desenho, planta, margem e rumo da frente",
          d["ok"] and d["doc"]["versao"] == 2 and d["planta"] and d["margem_m"] == 0.5
          and d["rumo_frente"] == S.AURORA_FITA[2])
    r = cl.post("/api/nav", json={"doc": doc([laco]), "versao_base": 2})
    check("Desenho inválido pelo dashboard → 422 com a lista de erros",
          r.status_code == 422 and r.get_json()["erros"])
    r = cl.post("/api/nav", json={"doc": doc([mesa]), "versao_base": 2})
    check("Desenho válido pelo dashboard → salvo (versão 3)",
          r.status_code == 200 and r.get_json()["doc"]["versao"] == 3)
    r = cl.post("/api/nav/editar", json={"acao": "inicio"})
    check("/api/nav/editar abre a trava", r.status_code == 200 and nav.editando())
    cl.post("/api/nav/editar", json={"acao": "fim"})
    check("GET /mapa com login → 200", cl.get("/mapa").status_code == 200)


# ─────────────────────────────────────────────
def test_planejador():
    section("10. Planejador de rota — contorna as áreas, respeita a margem")
    import numpy as np
    from slam.planejador import Planta, Planejador, comprimento
    # Sala de mentira: 8 × 5 m de chão livre, paredes de 1 célula, cinza fora.
    res = 0.05
    W, H = 200, 140
    cinza = np.full((H, W), 128, dtype=np.uint8)
    cinza[20:120, 20:180] = 255
    cinza[20, 20:180] = 0; cinza[119, 20:180] = 0
    cinza[20:120, 20] = 0; cinza[20:120, 179] = 0
    meta = {"res": res, "min_x": 0.0, "max_y": H * res}
    pl = Planta(cinza, meta)
    # Chão livre: x de 1,05 a 8,95; y de 1,05 a 5,95.
    mesa = {"pontos": [[4.0, 2.5], [5.0, 2.5], [5.0, 4.5], [4.0, 4.5]]}
    p = Planejador(pl, [mesa], 0.50)

    pts, mot = p.planejar((2.0, 3.5), (7.0, 3.5))
    check("Há rota contornando a mesa", pts is not None, mot)

    def pior_folga(pontos):
        pior = 9.0
        for a, b in zip(pontos, pontos[1:]):
            n = int(math.hypot(b[0] - a[0], b[1] - a[1]) / 0.02) + 1
            for k in range(n + 1):
                t = k / n
                pior = min(pior, p.folga(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
        return pior
    pf = pior_folga(pts)
    check("Em nenhum ponto da rota o centro chega a menos da margem (±1 célula)",
          pf >= 0.50 - res, f"pior folga {pf * 100:.0f} cm")
    check("A rota vira poucos trechos retos (o robô gira nos pontos)",
          2 < len(pts) <= 6, f"{len(pts)} pontos, {comprimento(pts):.2f} m")
    check("A rota começa na origem e termina no destino",
          pts[0] == (2.0, 3.5) and pts[-1] == (7.0, 3.5))

    pts2, _ = p.planejar((2.0, 1.8), (2.0, 5.0))
    check("Sem nada no caminho: um trecho reto só", pts2 is not None and len(pts2) == 2)

    ok, mot = p.planejar((2.0, 3.5), (4.5, 3.5))
    check("Destino dentro da mesa → recusado", ok is None and "destino" in mot, mot)
    ok, mot = p.planejar((2.0, 3.5), (5.3, 3.5))
    import re
    fol = re.search(r"folga (\d+) cm", mot or "")
    # O contorno rasterizado cresce a área em até 1 célula (5 cm): conservador.
    check("Destino a 30 cm da mesa (margem 50) → recusado; folga lida 25–30 cm",
          ok is None and fol and 25 <= int(fol.group(1)) <= 30, mot)
    ok, mot = p.planejar((1.2, 3.5), (7.0, 3.5))
    check("Robô a 15 cm da parede → recusado (não sai de dentro da margem)",
          ok is None and "robô" in mot, mot)
    ok, mot = p.planejar((2.0, 3.5), (12.0, 3.5))
    check("Destino fora da planta → recusado", ok is None and "fora" in mot, mot)
    check("O cinza (nunca visto) é proibido: fora da sala não é chão",
          not p.livre(0.5, 3.5))

    # VÃO JUSTO (10/11/2026, M5–M10): duas mesas giradas deixam 1,10 m para
    # 1,00 de margem. A visada em células ligava centros de célula e a rota
    # encostava ~2 cm na margem; a missão (reta_passavel, a cada 2 cm, da
    # posição real) recusava 3× em 0,1 s. Toda reta da rota tem de passar na
    # régua da missão, de qualquer ponto de partida.
    def girada(cx, cy, w, h, ang):
        a = math.radians(ang)
        u, v = (math.cos(a), math.sin(a)), (-math.sin(a), math.cos(a))
        return {"pontos": [[cx + sx * w / 2 * u[0] + sy * h / 2 * v[0],
                            cy + sx * w / 2 * u[1] + sy * h / 2 * v[1]]
                           for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]}
    m_a = girada(3.0, 3.5, 1.0, 2.0, 28.4)
    m_b = girada(5.1, 3.5, 1.0, 2.0, 28.4)       # vão de ~1,1 m entre as duas
    pj = Planejador(pl, [m_a, m_b], 0.50, 0.08)
    ruins, rotas = [], 0
    # (o planejador antigo: 8 retas recusadas nestas 44 partidas)
    for i in range(11):
        for oy in (1.55, 1.62, 1.68, 1.75):
            r, _ = pj.planejar((round(3.90 + 0.03 * i, 3), oy), (4.10, 5.4))
            if r is None:
                continue
            rotas += 1
            ruins += [(round(a[0], 2), round(a[1], 2)) for a, b in zip(r, r[1:])
                      if not pj.reta_passavel(a, b)]
    check("Vão justo: toda reta da rota passa na régua da missão (não replaneja à toa)",
          rotas >= 40 and not ruins, f"{rotas} rotas, retas recusadas em {ruins[:4]}")
    # AVISO DE VÃO JUSTO (10/11): o mapa marca a passagem com < 10 cm além
    # da margem de cada lado; uma passagem folgada e a sala livre, não
    def ret(x0, x1, y0, y1):
        return {"pontos": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}
    # mesas alinhadas, vão de 1,10 m entre elas; 1,45 m até as paredes
    justo = Planejador(pl, [ret(2.5, 3.5, 2.5, 4.5), ret(4.6, 5.6, 2.5, 4.5)], 0.50, 0.08)
    vj = justo.vaos_justos()
    perto = [v for v in vj if math.hypot(v["x"] - 4.05, v["y"] - 3.5) < 0.6]
    check("Vão justo: o vão de 1,10 m entre as mesas é avisado, com sobra de 0–10 cm",
          len(vj) == 1 and len(perto) == 1 and 0.0 <= perto[0]["sobra_m"] < 0.10, f"{vj}")
    folgado = Planejador(pl, [ret(2.5, 3.5, 2.5, 4.5), ret(5.0, 6.0, 2.5, 4.5)], 0.50, 0.08)
    check("Vão folgado (1,5 m) e sala com uma mesa no meio: nenhum aviso",
          not folgado.vaos_justos() and not p.vaos_justos(),
          f"{folgado.vaos_justos()} · {p.vaos_justos()}")

    # Corredor estreito: duas mesas deixando 0,90 m (< 2 × 0,50) entre elas.
    muro1 = {"pontos": [[4.0, 1.0], [5.0, 1.0], [5.0, 3.0], [4.0, 3.0]]}
    muro2 = {"pontos": [[4.0, 3.9], [5.0, 3.9], [5.0, 6.0], [4.0, 6.0]]}
    p2 = Planejador(pl, [muro1, muro2], 0.50)
    ok, mot = p2.planejar((2.0, 3.45), (7.0, 3.45))
    check("Corredor de 0,90 m com margem de 50 cm → sem caminho (não espreme)",
          ok is None and "não há caminho" in mot, mot)
    p3 = Planejador(pl, [muro1, muro2], 0.40)
    ok, _ = p3.planejar((2.0, 3.45), (7.0, 3.45))
    check("O mesmo corredor com margem de 40 cm → passa (a margem decide)", ok is not None)

    # A rota no /mapa: só mostra, exige login e pose válida.
    from PIL import Image
    from slam.mapa_nav import NavStore
    from core.motor_driver import MotorDriver
    from web.server import create_app
    tmp = tempfile.mkdtemp(prefix="fase4_rota_")
    SHA = "d" * 64
    Image.fromarray(cinza, mode="L").save(os.path.join(tmp, "m_planta.png"))
    with open(os.path.join(tmp, "m_planta.json"), "w", encoding="utf-8") as f:
        json.dump(dict(meta, mapa_sha256=SHA, largura_px=W, altura_px=H,
                       eixo_paredes_deg=0.0, paredes=[]), f)
    nav = NavStore(os.path.join(tmp, "nav"), SHA, 0.50,
                   planta_json=os.path.join(tmp, "m_planta.json"))
    ok, _ = nav.salvar({"mapa_sha256": SHA, "areas": [dict(mesa, id="a1", nome="M1")],
                        "pois": [{"nome": "balcao", "x": 7.0, "y": 3.5}]}, "operador", 0)

    class _Fonte:
        fonte = "aurora"
        def __init__(self): self.p = Pose(2.0, 3.5, 0.0, time.monotonic())
        def pose_valida(self, max_idade_s=None): return self.p
        def motivo(self, max_idade_s=None): return "" if self.p else "desconectado"
        def health(self): return {"fonte": "aurora", "valida": self.p is not None}
    fonte_ = _Fonte()
    app = create_app(motors=MotorDriver(), state={"robot_id": 1},
                     pose_source=fonte_, nav=nav)
    cl = app.test_client()
    check("GET /api/nav/rota sem login → 401",
          cl.get("/api/nav/rota?poi=balcao").status_code == 401)
    cl.post("/login", data={"usuario": "operador", "senha": _SENHA})
    d = cl.get("/api/nav/rota?poi=balcao").get_json()
    check("Com login e pose válida → rota até o POI, contornando a mesa",
          d["ok"] and len(d["pontos"]) > 2 and d["comprimento_m"] > 5.0,
          f"{d.get('comprimento_m')} m")
    fonte_.p = None
    r = cl.get("/api/nav/rota?poi=balcao")
    check("Pose inválida → 409, sem rota", r.status_code == 409
          and "pose" in r.get_json()["motivo"])
    check("POI que não existe → 404",
          cl.get("/api/nav/rota?poi=nada").status_code == 404)

    # P1 (29/09): robô parado DENTRO da folga extra (entre 50 e 55 cm da
    # mesa) — a rota não pode começar com um trecho de poucos cm.
    ok_, _ = p.planejar((3.47, 3.5), (2.0, 5.3))
    menor = min(math.hypot(b_[0] - a_[0], b_[1] - a_[1]) for a_, b_ in zip(ok_, ok_[1:]))
    check("Robô parado a 53 cm da mesa: sem trecho minúsculo no começo (P1)",
          ok_ is not None and menor >= 0.15, f"menor trecho {menor * 100:.0f} cm, {len(ok_)} pontos")

    fina = {"pontos": [[3.0, 1.0], [3.02, 1.0], [3.02, 6.0], [3.0, 6.0]]}
    p4 = Planejador(pl, [fina], 0.50)
    ok, mot = p4.planejar((2.0, 3.5), (6.0, 3.5))
    check("Área mais fina que uma célula (2 cm) ainda bloqueia", ok is None, mot)


# ─────────────────────────────────────────────
# P0 — O ROBÔ DE MENTIRA
# ─────────────────────────────────────────────
class RoboSim:
    """Anda conforme o set_speed, como o robô medido em 22/09: abaixo de 8%
    não anda; 8% = 8,8 cm/s; 12% = 21,7 cm/s. O motor esquerdo é 3% mais
    forte (a assimetria que a malha de rumo corrige). Rodas a 37 cm."""
    BITOLA = 0.37

    def __init__(self, x, y, rumo, clock):
        self.x, self.y, self.rumo = x, y, rumo       # rumo: Aurora (esquerda +)
        self.clock = clock
        self.esq = self.dir = 0.0
        self.maior = 0.0
        self._emergency = False
        self.current_left_tps = self.current_right_tps = 0.0   # como no robô: fica 0
        self.left_ticks_odo = self.right_ticks_odo = 0.0     # contadores dos Hall
        self.rodas_no_ar = False
        self.empurrao = None          # (vx, vy) m/s aplicados por fora
        self.pose_ok = True
        self.bno_ok = True
        self.bno_invertido = False
        self.bloqueado = False
        self.v = 0.0                 # velocidade linear atual (m/s)
        self.w = 0.0                 # velocidade de giro atual (rad/s)

    # interface do motor_driver
    def set_speed(self, e, d, segurar_parada=False):
        self.esq, self.dir = float(e), float(d)
        self.segura = segurar_parada
        self.maior = max(self.maior, abs(e), abs(d))

    def stop(self):
        self.esq = self.dir = 0.0

    @staticmethod
    def _v(p):
        a = abs(p)
        if a < 8.0:
            return 0.0
        return math.copysign(0.088 + (a - 8.0) * (0.217 - 0.088) / 4.0, p)

    def passo(self, dt):
        _v = getattr(self, "vel", None) or self._v      # robô 2: a curva dele
        vl, vr = _v(self.esq) * getattr(self, "assimetria", 1.03), _v(self.dir)
        # ARRASTO (bancada da curva, 29/10 14h): uma roda que não anda para a
        # frente enquanto a outra anda é ARRASTADA pelo chão — solta, a
        # arrasto["livre"] da outra; freada, a arrasto["freio"]; a ré soma o
        # dela (a 8%, −8,8 cm/s) ao arrasto do freio.
        arr = getattr(self, "arrasto", None)
        if arr and not self.rodas_no_ar:
            def _arr(cmd, v_cmd, v_outra):
                # ré de GIRO (a ≥ 8%, as duas rodas tracionando) não é arrastada:
                # só a parada e a ré curta da curva (que vêm com segurar_parada)
                if v_outra <= 0 or cmd >= 8.0 or (cmd < 0 and not getattr(self, "segura", False)):
                    return v_cmd
                k = arr["freio"] if (getattr(self, "segura", False) or cmd < 0) else arr["livre"]
                return k * v_outra + min(0.0, v_cmd)
            vl, vr = _arr(self.esq, vl, vr), _arr(self.dir, vr, vl)
        # DEGRAU (junção de pisos da porta, 28/10 17:27): numa faixa de x, para
        # a frente com força média abaixo de pct, motor trava — rodas paradas.
        dg = getattr(self, "degrau", None)
        # por_roda (10/11, porta P3): cada roda precisa da força sozinha —
        # com uma no piso e a outra no teto, não sobe.
        patina = (0.0, 0.0)
        forca = (min(self.esq, self.dir) if dg and dg.get("por_roda")
                 else (self.esq + self.dir) / 2)
        if (dg and dg["x"][0] <= self.x <= dg["x"][1] and self.esq > 0 and self.dir > 0
                and forca < dg["pct"]):
            # patina (10/11, 14:25): travado, a roda mais forte gira no lugar
            # e os Hall dela contam — as rodas "andam", o robô não
            if dg.get("patina"):
                patina = (abs(vl), 0.0) if vl > vr else (0.0, abs(vr))
            vl = vr = 0.0
        circ = 0.50 / 45
        # No robô, current_*_tps fica em ZERO com set_speed (o motor_driver só
        # o atualiza com o PID ligado) — o de mentira imita isso, e quem
        # conta de verdade são os contadores dos Hall (achado na P3, 29/09).
        if self.empurrao:
            self.x += self.empurrao[0] * dt
            self.y += self.empurrao[1] * dt
        elif self.rodas_no_ar:
            self.left_ticks_odo += abs(vl) * dt / circ
            self.right_ticks_odo += abs(vr) * dt / circ
        else:
            # no chão, os Hall contam o que as rodas ANDAM (28/10: contando o
            # comando, depois de cada trava no degrau as rodas "andavam" na
            # frente do corpo e o vigia de patinagem disparava)
            meia = self.w * self.BITOLA / 2
            self.left_ticks_odo += (abs(self.v - meia) + patina[0]) * dt / circ
            self.right_ticks_odo += (abs(self.v + meia) + patina[1]) * dt / circ
        if self.rodas_no_ar:
            return
        v_cmd, w_cmd = (vl + vr) / 2, (vr - vl) / self.BITOLA
        # a RAMPINHA (28/10): uma inclinação só ao longo de x — indo para +x
        # SOBE (a carga tira "vmenos": a 8% quase para), indo para −x DESCE
        # (anda "vmais" além do comando)
        # (desce_x, 12/11: a inclinação ao contrário — indo para +x DESCE; a
        # descida para dentro da sala depois da soleira, 11/11 19:30)
        if dg and dg.get("rampa") and dg["rampa"][0] <= self.x <= dg["rampa"][1] and v_cmd > 0:
            if (math.cos(math.radians(self.rumo)) > 0) != bool(dg.get("desce_x")):
                v_cmd = max(0.0, v_cmd - dg["vmenos"])
            else:
                v_cmd += dg["vmais"]
        w_cmd *= getattr(self, "fator_giro", 1.0)     # atrito alto: o giro rende menos
        # PISO PESADO (30/09/2026): num ponto da sala, pulsos de giro a 8% não
        # renderam nada (rodízio/piso segurando). Girando no lugar abaixo desta
        # força, o robô não sai do lugar.
        lim = getattr(self, "giro_min_pct", 0.0)
        if lim and self.esq * self.dir < 0 and max(abs(self.esq), abs(self.dir)) < lim:
            w_cmd = 0.0
        # SOLTAR × CONTINUAR (P5, 26/10): parado, girar no lugar pede
        # giro_estatico_pct; já girando, a força normal basta (rodízio virou).
        est = getattr(self, "giro_estatico_pct", 0.0)
        if (est and self.esq * self.dir < 0 and abs(self.w) < 0.05
                and max(abs(self.esq), abs(self.dir)) < est):
            w_cmd = 0.0
        # PRESO POR UM TEMPO (P5, 26/10): girando no lugar, não sai do lugar
        # nos primeiros giro_preso_s segundos de comando, com qualquer força.
        if getattr(self, "giro_preso_s", 0.0) > 0 and self.esq * self.dir < 0:
            self.giro_preso_s -= dt
            w_cmd = 0.0
        # INÉRCIA (P2, 29/09): o robô demora a ganhar giro e continua girando
        # depois de parar — a 8% ~30 °/s e ~15° de inércia. Constante de
        # tempo de 0,5 s no giro e 0,3 s na reta.
        # ROBÔ 2 (17/11/2026, bancada_giro no chão): leve, gira muito mais com
        # pouca força. giro2 = {k °/s por % acima de p0, tau da subida, e a
        # parada: "desacel" °/s² constante (atrito seco, o melhor ajuste) ou
        # "tau_parada" s (viscoso)}. Ajustado a 8% → 82 °/s e 67° de inércia;
        # 6% → 58 °/s e 35°; 5% → 45 °/s e 26°.
        g2 = getattr(self, "giro2", None)
        if g2 and self.esq * self.dir < 0:
            p = max(abs(self.esq), abs(self.dir))
            w_cmd = math.copysign(math.radians(max(0.0, p - g2["p0"]) * g2["k"]),
                                  self.dir - self.esq)          # direita mais forte = esquerda (+)
            self.w += (w_cmd - self.w) * min(1.0, dt / g2["tau"])
        elif g2 and self.esq == 0.0 and self.dir == 0.0 and self.w:
            if "desacel" in g2:
                dw = math.radians(g2["desacel"]) * dt
                self.w = 0.0 if abs(self.w) <= dw else self.w - math.copysign(dw, self.w)
            else:
                self.w -= self.w * min(1.0, dt / g2["tau_parada"])
        else:
            self.w += (w_cmd - self.w) * min(1.0, dt / getattr(self, "tau_giro", 0.5))
        # P3: desliza ~7 cm a ~22 cm/s; 27/10: a 8% (~9 cm/s), < 1 cm — freando,
        # o deslize cresce com v² (constante de tempo proporcional a v).
        tau_v = 0.6 if v_cmd else max(0.05, 0.07 * abs(self.v) / 0.217 ** 2)
        # POUCO ATRITO (rodízios de 75 mm, 09/11): mais rápido que o comando,
        # o robô só perde o embalo devagar (tau_embalo s) — a 8% chegava ao
        # ponto da base a 20–27 cm/s. Parado de vez (stop, freio), igual.
        te = getattr(self, "tau_embalo", 0.0)
        if te and v_cmd and abs(self.v) > abs(v_cmd):
            tau_v = te
        self.v += (v_cmd - self.v) * min(1.0, dt / tau_v)
        a = math.radians(self.rumo)
        self.x += self.v * math.cos(a) * dt
        self.y += self.v * math.sin(a) * dt
        dgiro = math.degrees(self.w * dt)
        # TRANCO DE RUMO NA LARGADA (porta, 28/10 16:52): andando para a
        # frente, o rumo escorrega tranco = [°/s, segundos] — o BNO vê, a malha
        # corrige; o que fica é o desvio lateral.
        tr = getattr(self, "tranco", None)
        if tr and tr[1] > 0 and self.esq > 0 and self.dir > 0 and self.v > 0.02:
            dgiro += tr[0] * dt
            tr[1] -= dt
        self.rumo = normaliza_graus(self.rumo + dgiro)
        # ESCORREGA NO GIRO (30/09/2026): um giro final de 174° levou o centro
        # 11 cm para o lado (trena e Aurora concordando). k em m por grau.
        k = getattr(self, "escorrega_giro", 0.0)
        if k:
            a = math.radians(self.rumo)
            self.x += k * abs(dgiro) * math.sin(a)      # para a DIREITA do robô
            self.y -= k * abs(dgiro) * math.cos(a)


# ROBÔ 2 (17/11/2026): a curva força × velocidade medida pelos Hall (trena
# confere) — 5% ≈ 11, 6% ≈ 15, 8% ≈ 22, 10% ≈ 30 cm/s — e os dois modelos de
# giro que cabem nas medidas (o seco é o melhor ajuste; o viscoso, o pior caso).
def vel_robo2(p):
    a = abs(p)
    return 0.0 if a < 3.5 else math.copysign((a - 2.0) * 0.037, p)


GIRO2_SECO    = {"k": 20.0, "p0": 2.0, "tau": 1.3, "desacel": 55.0}
GIRO2_VISCOSO = {"k": 20.0, "p0": 3.0, "tau": 0.7, "tau_parada": 0.7}


class PoseSim:
    """A pose do Aurora como ela chega de verdade: 10 leituras/s, com ~0,1 s
    de ATRASO e um pouco de RUÍDO (±5 mm, ±0,5°). Sem isso, a P0 não via a
    oscilação que apareceu na 2ª P3 (29/09)."""
    fonte = "aurora"

    def __init__(self, r):
        import random
        self.r = r
        self._rnd = random.Random(29)
        self._hist = []
        self._ult = None
        self._t_leitura = -1.0
        # status 3 do Aurora (otimização do mapa) já recebidos (12/11/2026)
        self.otimizacoes = 0

    def pose_valida(self, max_idade_s=None):
        if not self.r.pose_ok:
            return None
        agora = self.r.clock()
        self._hist.append((agora, self.r.x, self.r.y, self.r.rumo))
        # ~0,3 s de atraso: foi o que a P4 (29/09) mostrou girando a 30°/s.
        while len(self._hist) > 2 and self._hist[1][0] <= agora - 0.3:
            self._hist.pop(0)
        if self._ult is None or agora - self._t_leitura >= 0.1:
            t, x, y, rumo = self._hist[0]
            g = self._rnd.gauss
            self._ult = Pose(x + g(0, 0.005), y + g(0, 0.005), rumo + g(0, 0.5), agora)
            self._t_leitura = agora
        return self._ult

    def motivo(self, max_idade_s=None):
        return "" if self.r.pose_ok else getattr(self.r, "pose_motivo", "rastreio perdido")


class BnoSim:
    """O BNO085: a DIREITA aumenta (o contrário do Aurora), com zero próprio."""
    def __init__(self, r):
        self.r = r

    @property
    def healthy(self):
        return self.r.bno_ok

    @property
    def yaw_deg(self):
        s = 1 if self.r.bno_invertido else -1
        return normaliza_graus(s * self.r.rumo + 37.0)


class BumperSim:
    """O C1: bloqueado = algo a menos de 50 cm; perto_m = o ponto mais perto
    no arco da frente; lidar_ok = dado fresco (fail-closed)."""
    def __init__(self, r):
        self.r = r

    @property
    def healthy(self):
        return getattr(self.r, "lidar_ok", True)

    @property
    def blocked_front(self):
        if not self.healthy:
            return True
        p = getattr(self.r, "perto_m", None)
        return self.r.bloqueado or (p is not None and p < 0.50)

    def health(self):
        p = getattr(self.r, "perto_m", None)
        if self.r.bloqueado and p is None:
            p = 0.10
        return {"healthy": self.healthy, "nearest_m": p}

    def frente_na_faixa(self, meia_largura_m, ate_m):
        """13/11: r.frente = pontos à frente do C1, (frente_m, lado_m)."""
        if not self.healthy:
            return None
        us = [u for u, v in (getattr(self.r, "frente", None) or ())
              if u < ate_m and abs(v) <= meia_largura_m]
        return min(us) if us else None


def corpo_largura(meia_m):
    """Troca a meia largura do corpo (slam.corpo) e devolve a anterior.
    10/11/2026: o robô 1 passou a 50 cm (com as bandejas). O CANTO simulado
    (a folha 5 cm para dentro do vão, chegada a 90°) foi desenhado para o
    corpo de 42: com 50 a curva não cabe ali e o planejador escolhe o pivô
    (testado à parte). Os testes da MECÂNICA da curva seguem com 42; o mapa
    real da P3 com 50 cm planeja curva (raio 45), conferido em 10/11."""
    import slam.corpo as _c
    antes = _c.ROBO_MEIA_LARGURA_M
    _c.ROBO_MEIA_LARGURA_M = meia_m
    _c._RAIO_CORPO = math.hypot(max(_c.ROBO_FRENTE_M, _c.ROBO_TRAS_M), meia_m)
    return antes


def montar_missao(x0=2.0, y0=3.5, rumo0=0.0, areas=(), pois=(), base=(2.0, 3.5, 0.0),
                  parede_porta=False, portas=(), canto=False):
    import numpy as np
    from PIL import Image
    from slam.mapa_nav import NavStore
    from slam.missao import Missao, malha_da_missao
    from core.heading_assist import HeadingAssist
    res, W, H = 0.05, 200, 140
    cinza = np.full((H, W), 128, dtype=np.uint8)
    cinza[20:120, 20:180] = 255
    cinza[20, 20:180] = 0; cinza[119, 20:180] = 0
    cinza[20:120, 20] = 0; cinza[20:120, 179] = 0
    if parede_porta:
        # PORTA (27/10): parede de 20 cm em x = 5,0–5,2 m com vão de 85 cm em
        # y = 3,075–3,925 m, e duas manchas de "parede" da coleta dentro do vão.
        cinza[20:120, 100:104] = 0
        cinza[H - 78:H - 61, 100:104] = 255          # linhas da imagem: topo = +y
        cinza[H - 70, 101] = 0; cinza[H - 66, 102] = 0
        # (A folha gravada meio aberta de 23/10 saía aqui pela limpeza do giro
        # da folha; desde 28/10 quem a tira é a L3 — testada na própria seção.)
    if canto:
        # O CANTO da sala do maker-corredor (28/10): do lado de cá da porta,
        # a parede da FOLHA encostada sai do batente de baixo, em ângulo reto,
        # 1,2 m para dentro (face em y = 3,15, 7 cm para dentro do vão); o
        # ARMÁRIO fecha o canto a 1,27 m do meio da parede (face em x = 3,83).
        # Só se chega à porta por cima (+y), de lado.
        lin = lambda y_: int((H * res - y_) / res)
        cinza[lin(3.13), int(3.80 / res):100] = 0
        cinza[lin(3.95):lin(3.13) + 1, int(3.80 / res)] = 0
    tmp = tempfile.mkdtemp(prefix="fase4_missao_")
    SHA = "e" * 64
    Image.fromarray(cinza, mode="L").save(os.path.join(tmp, "m_planta.png"))
    with open(os.path.join(tmp, "m_planta.json"), "w", encoding="utf-8") as f:
        json.dump({"mapa_sha256": SHA, "res": res, "min_x": 0.0, "max_y": H * res,
                   "largura_px": W, "altura_px": H, "eixo_paredes_deg": 0.0,
                   "paredes": []}, f)
    nav = NavStore(os.path.join(tmp, "nav"), SHA, 0.50,
                   planta_json=os.path.join(tmp, "m_planta.json"))
    ok, r = nav.salvar({"mapa_sha256": SHA, "areas": list(areas), "pois": list(pois),
                        "portas": list(portas)}, "operador", 0)
    assert ok, r
    c = Relogio()
    robo = RoboSim(x0, y0, rumo0, c)
    state = {"mode": "JOYSTICK", "battery": {"missao_permitida": True, "nivel": "ok"}}
    assist = malha_da_missao(S)          # a MESMA fábrica do main.py
    mis = Missao(motors=robo, pose_source=PoseSim(robo), heading=BnoSim(robo),
                 bumper=BumperSim(robo), nav=nav, assist=assist, state=state, cfg=S,
                 base_poi={"nome": "base", "x": base[0], "y": base[1], "rumo": base[2]},
                 historico=os.path.join(tmp, "missoes.jsonl"),
                 traco_dir=os.path.join(tmp, "tracos"), clock=c, replano_em_thread=False)
    return mis, robo, c, state, nav, tmp


def rodar(mis, robo, c, segundos, durante=None):
    for k in range(int(segundos / 0.02)):
        robo.passo(0.02)
        c.anda(0.02)
        mis.tick(0.02)
        if durante:
            durante(k * 0.02)
        if not mis.ativa and k > 2:
            return k * 0.02
    return segundos


def esperando(mis) -> bool:
    """A missão está na PAUSA DO OBSTÁCULO (13/11)?"""
    return bool(mis.m and mis.m.get("pausa_obst"))


def ir(mis, nome):
    pts, _, motivo = mis.planejar(nome)
    if pts is None:
        return False, motivo
    return mis.iniciar(nome, "operador", [list(p) for p in pts])


def test_missao():
    section("11. MISSÃO — P0: o robô de mentira vai até o POI")
    mesa = {"id": "a1", "nome": "M1", "pontos": [[4.0, 2.5], [5.0, 2.5], [5.0, 4.5], [4.0, 4.5]]}
    pois = [{"nome": "frente", "x": 3.5, "y": 3.5, "rumo": None},
            {"nome": "lado", "x": 2.0, "y": 5.3, "rumo": None},
            {"nome": "atras_mesa", "x": 7.0, "y": 3.5, "rumo": 180.0}]

    mis, robo, c, st, nav, tmp = montar_missao(areas=[mesa], pois=pois)
    ok, msg = ir(mis, "frente")
    t = rodar(mis, robo, c, 60)
    d = math.hypot(robo.x - 3.5, robo.y - 3.5)
    check("Reto 1,5 m à frente: chega a menos de 15 cm e para",
          mis.resultado and mis.resultado["ok"] and d < 0.15,
          f"{d * 100:.1f} cm em {t:.1f} s — {mis.resultado and mis.resultado['texto']}")
    check("Nunca passou de 12% em nenhuma roda", robo.maior <= S.MISSAO_TETO_PCT + 1e-9,
          f"máx {robo.maior:.1f}%")
    check("Ao terminar: motores parados e modo de volta a Joystick",
          robo.esq == 0 and robo.dir == 0 and st["mode"] == "JOYSTICK")
    check("A fala de começo e a de chegada foram pedidas",
          mis.fala and mis.fala["grupo"] == "missao_chegou" and mis.fala["id"] == 2)
    esperar(lambda: os.path.isfile(getattr(mis, "traco_ultimo", "") or ""), 2.0)
    time.sleep(0.2)
    tr = open(mis.traco_ultimo, encoding="utf-8").read().splitlines() \
        if os.path.isfile(getattr(mis, "traco_ultimo", "") or "") else []
    check("Traço de diagnóstico do reto gravado (50 Hz, BNO, referência, comando, pose, mira)",
          len(tr) > 100 and tr[1].startswith("t_s,trecho,bno_graus,ref_graus")
          and any(l.split(",")[-2] for l in tr[2:]),        # a mira conferiu
          f"{len(tr)} linhas")

    ok, msg = ir(mis, "lado")
    rodar(mis, robo, c, 60)
    d = math.hypot(robo.x - 2.0, robo.y - 5.3)
    check("Com giro grande: gira, anda e chega a menos de 15 cm",
          mis.resultado["ok"] and d < 0.15, f"{d * 100:.1f} cm — {mis.resultado['texto']}")

    mis, robo, c, st, nav, tmp = montar_missao(areas=[mesa], pois=pois)
    plan = nav.planejador()
    fora = []
    ok, msg = ir(mis, "atras_mesa")
    rodar(mis, robo, c, 120, lambda t: fora.append(1) if not plan.livre(robo.x, robo.y) else None)
    d = math.hypot(robo.x - 7.0, robo.y - 3.5)
    check("Contornando a mesa (vários trechos): chega a menos de 15 cm",
          mis.resultado["ok"] and d < 0.15, f"{d * 100:.1f} cm — {mis.resultado['texto']}")
    check("Em nenhum instante o centro entrou na margem", not fora, f"{len(fora)} ciclos fora")
    check("POI com rumo: termina virado para ele (±5°)",
          abs(normaliza_graus(robo.rumo - 180.0)) <= 5.0, f"rumo {robo.rumo:.1f}°")
    linhas = open(os.path.join(tmp, "missoes.jsonl"), encoding="utf-8").read().splitlines()
    check("A missão foi para o histórico", len(linhas) == 1 and json.loads(linhas[0])["ok"])

    ok, _ = ir(mis, "base")
    rodar(mis, robo, c, 120)
    d = math.hypot(robo.x - 2.0, robo.y - 3.5)
    check("Voltar para a base: chega a menos de 10 cm e virado para o rumo da fita",
          mis.resultado["ok"] and d < 0.10 and abs(normaliza_graus(robo.rumo)) <= 5.0,
          f"{d * 100:.1f} cm, rumo {robo.rumo:.1f}° — {mis.resultado['texto']}")
    check("Na base, a fala é a de chegada na base",
          mis.fala["grupo"] == "missao_chegou_base")

    section("12. MISSÃO — o que faz parar (e não retoma); o obstáculo PAUSA (13/11)")

    def cenario(nome_poi, acao, quando=1.5, depois=4.0):
        m_, r_, c_, st_, n_, t_ = montar_missao(areas=[mesa], pois=pois)
        ir(m_, nome_poi)
        feito = {"v": False}

        def gatilho(t):
            if t >= quando and not feito["v"]:
                feito["v"] = True
                acao(m_, r_, st_)
        rodar(m_, r_, c_, 30, gatilho)
        for _ in range(150):         # 3 s: a inércia do robô acaba
            r_.passo(0.02); c_.anda(0.02); m_.tick(0.02)
        pos = (r_.x, r_.y)
        for _ in range(int(depois / 0.02)):
            r_.passo(0.02); c_.anda(0.02); m_.tick(0.02)
        parado = math.hypot(r_.x - pos[0], r_.y - pos[1]) < 0.005
        return m_, r_, parado

    m_, r_, parado = cenario("frente", lambda m, r, s: setattr(r, "bloqueado", True))
    check("Obstáculo no meio do caminho → PARA e espera, sem cancelar (13/11)",
          m_.ativa and esperando(m_) and parado, m_.resultado and m_.resultado["texto"])
    m_, r_, parado = cenario("frente", lambda m, r, s: setattr(r, "lidar_ok", False))
    check("C1 sem dado no meio do caminho → cancela (fail-closed) e não retoma",
          bool(m_.resultado) and not m_.resultado["ok"] and "C1" in m_.resultado["texto"]
          and parado, m_.resultado and m_.resultado["texto"])

    m_, r_, parado = cenario("frente", lambda m, r, s: setattr(r, "pose_ok", False))
    check("Pose do Aurora inválida → cancela, com a fala 'perdi a localização'",
          not m_.resultado["ok"] and "localização" in m_.resultado["texto"]
          and m_.fala["grupo"] == "missao_perdido" and parado)
    m_, r_, parado = cenario("frente", lambda m, r, s: setattr(r, "bno_ok", False))
    check("BNO sem sinal → cancela", not m_.resultado["ok"] and "BNO" in m_.resultado["texto"])
    m_, r_, parado = cenario("frente", lambda m, r, s: s.update(
        battery={"missao_permitida": False, "nivel": "critica"}))
    check("Bateria sem permissão no meio → cancela",
          not m_.resultado["ok"] and "bateria" in m_.resultado["texto"])
    # 04/12/2026: na "baixa" a missão nova é recusada, mas a que anda termina.
    m_, r_, parado = cenario("frente", lambda m, r, s: s.update(
        battery={"missao_permitida": False, "missao_continua": True, "nivel": "baixa"}))
    check("Bateria 'baixa' no meio → a missão segue até o fim",
          m_.resultado and m_.resultado["ok"], m_.resultado and m_.resultado["texto"])
    m_, r_, parado = cenario("frente", lambda m, r, s: s.update(
        battery={"missao_permitida": False, "missao_continua": False, "nivel": "critica"}))
    check("Bateria 'critica' no meio → cancela",
          not m_.resultado["ok"] and "bateria" in m_.resultado["texto"])
    m_, r_, c_, st_, n_, t_ = montar_missao(x0=3.0, y0=3.5, areas=[mesa], pois=pois)   # longe da base (2,0; 3,5)
    st_["battery"] = {"missao_permitida": False, "missao_continua": True, "nivel": "baixa"}
    ok_n, msg_n = ir(m_, "frente")
    ok_b, msg_b = ir(m_, "base")
    check("Bateria 'baixa' → recusa missão nova, mas aceita a volta à base",
          not ok_n and "bateria" in msg_n and ok_b, f"{msg_n} | {msg_b}")
    st_["battery"] = {"missao_permitida": False, "missao_continua": False, "nivel": "critica"}
    ok_c, msg_c = ir(m_, "base")
    check("Bateria 'critica' → recusa até a volta à base", not ok_c and "bateria" in msg_c, msg_c)
    m_, r_, parado = cenario("frente", lambda m, r, s: m.cancelar("PARAR", operador=True))
    check("PARAR → cancela, calado (quem parou sabe)", not m_.resultado["ok"]
          and "PARAR" in m_.resultado["texto"] and m_.fala["grupo"] == "missao_inicio" and parado)
    m_, r_, parado = cenario("frente", lambda m, r, s: m.cancelar("joystick", operador=True))
    check("Joystick → cancela e devolve o modo Joystick",
          not m_.resultado["ok"] and m_.state["mode"] == "JOYSTICK" and parado)
    m_, r_, parado = cenario("frente", lambda m, r, s: s.update(fleet_estop=True))
    check("E-Stop geral da Torre → cancela",
          not m_.resultado["ok"] and "E-Stop" in m_.resultado["texto"])

    m_, r_, parado = cenario("lado", lambda m, r, s: setattr(r, "bno_invertido", True), quando=0.3)
    check("BNO com o SINAL trocado → cancela no giro ('discordam'), sem espiralar",
          not m_.resultado["ok"] and "discordam" in m_.resultado["texto"],
          m_.resultado["texto"])

    m_, r_, parado = cenario("frente", lambda m, r, s: setattr(r, "rodas_no_ar", True), quando=0.5)
    check("Rodas no ar (P1) → cancela em poucos segundos",
          not m_.resultado["ok"] and m_.resultado["duracao_s"] < 6.0,
          f"{m_.resultado['texto']} ({m_.resultado['duracao_s']} s)")

    def empurra(m, r, s):
        r.empurrao = (0.0, 0.25)
        r.rodas_no_ar = True
    m_, r_, parado = cenario("frente", empurra, quando=0.5)
    check("Empurrado de lado (pose anda, rodas não) → cancela",
          not m_.resultado["ok"], m_.resultado["texto"])

    section("13. MISSÃO — largada: o que impede de começar")
    mis, robo, c, st, nav, tmp = montar_missao(areas=[mesa], pois=pois)
    nav.editar("inicio", "operador")
    ok, msg = ir(mis, "frente")
    check("Editor aberto → não começa", not ok and "editado" in msg, msg)
    nav.editar("fim", "operador")
    robo.bloqueado = True
    ok, msg = ir(mis, "frente")
    check("Algo na frente (bumper) → não começa", not ok and "bumper" in msg, msg)
    robo.bloqueado = False
    pts, _, _ = mis.planejar("frente")
    torta = [list(p) for p in pts]
    torta[-1] = [torta[-1][0] + 0.5, torta[-1][1]]
    ok, msg = mis.iniciar("frente", "operador", torta)
    check("Rota diferente da que foi mostrada → recusa ('veja de novo')",
          not ok and "de novo" in msg, msg)
    ok, msg = ir(mis, "nao_existe")
    check("POI que não existe → recusa", not ok and "não encontrado" in msg, msg)
    ok1, _ = ir(mis, "frente")
    rodar(mis, robo, c, 1.0)
    ok2, _ = ir(mis, "lado")
    rodar(mis, robo, c, 60)
    check("Dois pedidos: vale o último", ok1 and ok2 and mis.resultado["ok"]
          and mis.resultado["destino"] == "lado", mis.resultado["texto"])
    ok, msg = ir(mis, "lado")
    check("Já no destino → recusa ('já está')", not ok and "já está" in msg, msg)

    # P6 (29/09): bumper de 20 cm no giro, 50 cm no reto (decisão do professor).
    def giro_com_obstaculo(dist, lidar_ok=True, quando=0.3):
        m6, r6, c6, s6, n6, t6 = montar_missao(areas=[mesa], pois=pois)
        ir(m6, "lado")                     # começa com um giro grande
        def acao(t):
            if t >= quando:
                r6.perto_m = dist
                r6.lidar_ok = lidar_ok
        for k in range(int(3.0 / 0.02)):   # 3 s: ainda girando
            r6.passo(0.02); c6.anda(0.02); m6.tick(0.02); acao(k * 0.02)
        return m6
    m6 = giro_com_obstaculo(0.35)
    check("Girando, algo a 35 cm do C1 NÃO cancela (bumper de 20 cm no giro)",
          m6.ativa, m6.resultado and m6.resultado["texto"])
    m6 = giro_com_obstaculo(0.15)
    check("Girando, algo a 15 cm do C1: para e espera", m6.ativa and esperando(m6),
          (m6.resultado or {}).get("texto", ""))
    m6 = giro_com_obstaculo(None, lidar_ok=False)
    check("Girando, LIDAR sem dado cancela (fail-closed mantido)", not m6.ativa)
    m7, r7, c7, s7, n7, t7 = montar_missao(areas=[mesa], pois=pois)
    ir(m7, "frente")                       # reto, sem giro
    rodar(m7, r7, c7, 1.0)
    r7.perto_m = 0.35
    rodar(m7, r7, c7, 1.0)
    check("Andando reto, algo a 35 cm: para e espera (bumper de 50 cm no reto)",
          m7.ativa and esperando(m7), m7.resultado and m7.resultado["texto"])

    # Volta do P-quina (29/09 18:24): chegando a um ponto de curva de frente
    # para uma mesa, o C1 a vê a ~40 cm. Na aproximação lenta, 30 cm.
    def reto_com_obstaculo(dist, zona_lenta):
        m9, r9, c9, s9, n9, t9 = montar_missao(areas=[mesa], pois=pois)
        ir(m9, "frente")                   # 1,5 m reto, sem giro
        def acao(t):
            falta = m9.m.get("falta", 9.0) if m9.m else 9.0
            if (falta < 0.55) == zona_lenta:
                r9.perto_m = dist
        for k in range(int(20 / 0.02)):
            r9.passo(0.02); c9.anda(0.02); m9.tick(0.02)
            if m9.ativa:
                acao(k * 0.02)
            elif k > 2:
                break
        return m9
    m9 = reto_com_obstaculo(0.40, zona_lenta=True)
    check("Aproximação lenta, algo a 40 cm do C1: NÃO cancela (bumper de 30 cm)",
          m9.resultado and m9.resultado["ok"], m9.resultado and m9.resultado["texto"])
    m9 = reto_com_obstaculo(0.25, zona_lenta=True)
    check("Aproximação lenta, algo a 25 cm do C1: para e espera",
          m9.ativa and esperando(m9), m9.resultado and m9.resultado["texto"])
    m9 = reto_com_obstaculo(0.40, zona_lenta=False)
    check("Reto a 12%, algo a 40 cm do C1: para e espera (bumper de 50 cm)",
          m9.ativa and esperando(m9), m9.resultado and m9.resultado["texto"])

    # 29/09 18:42: no ponto de curva, a reta até o próximo cruzava a margem.
    # Agora replaneja de onde está (decisão do professor) e chega.
    m11, r11, c11, s11, n11, t11 = montar_missao(areas=[mesa], pois=pois)
    replanos = []
    original = m11._replanejar
    m11._replanejar = lambda p, motivo: (replanos.append(motivo), original(p, motivo))
    ir(m11, "atras_mesa")                  # vários trechos, contornando a mesa
    empurrado = {"v": False}
    for k in range(int(150 / 0.02)):
        r11.passo(0.02); c11.anda(0.02); m11.tick(0.02)
        if (not empurrado["v"] and m11.m and m11.m["fase"] == "assentando"
                and m11.m["trecho"] == 0):
            # No 1º ponto de curva o robô "aparece" de frente para a mesa
            # (x 3,2; fora da margem): a reta até o próximo ponto a cruza.
            r11.x, r11.y, r11.v, r11.w = 3.2, 3.5, 0.0, 0.0
            empurrado["v"] = True
        if not m11.ativa and k > 2:
            break
    check("Reta até o próximo ponto cruzando a margem: replaneja de onde está e chega",
          empurrado["v"] and replanos and m11.resultado and m11.resultado["ok"],
          f"{len(replanos)} replanejamento(s) — " + (m11.resultado and m11.resultado["texto"] or ""))

    m12, r12, c12, s12, n12, t12 = montar_missao(areas=[mesa], pois=pois)
    ir(m12, "frente")
    rodar(m12, r12, c12, 1.0)
    r12.x, r12.y = 3.7, 3.5                # dentro da margem da mesa
    rodar(m12, r12, c12, 2.0)
    check("Centro dentro da margem: para com a fala de caminho apertado (não 'perdido')",
          m12.resultado and not m12.resultado["ok"] and m12.fala["grupo"] == "missao_apertado",
          m12.resultado and m12.resultado["texto"])

    # Volta do P-quina (29/09 18:31): giro contínuo caindo a ~2 °/s no canto.
    # Com atrito muito alto (rende 10%), a força sobe e ele chega.
    m10, r10, c10, s10, n10, t10 = montar_missao(areas=[mesa], pois=pois)
    r10.fator_giro = 0.10
    ok, _ = ir(m10, "lado")
    rodar(m10, r10, c10, 120)
    check("Atrito muito alto no giro contínuo: a força sobe (até o teto) e ele chega",
          m10.resultado and m10.resultado["ok"] and r10.maior <= S.MISSAO_TETO_PCT + 1e-9,
          (m10.resultado and m10.resultado["texto"]) + f" · máx {r10.maior:.0f}%")

    # Volta do P-quina (29/09 18:16): pulsos rendendo ~1°. Com atrito alto
    # (giro rende 35%), os pulsos se ajustam e ele aponta.
    m8, r8, c8, s8, n8, t8 = montar_missao(areas=[mesa], pois=pois)
    r8.fator_giro = 0.35
    ok, _ = ir(m8, "lado")
    rodar(m8, r8, c8, 90)
    check("Atrito alto no giro (pulsos rendendo pouco): os pulsos se ajustam e ele chega",
          m8.resultado and m8.resultado["ok"], m8.resultado and m8.resultado["texto"])

    # P5 (29/09): a 20 cm do ponto (entre "perto" e a tolerância) ele tem de
    # ANDAR o resto, e não declarar chegada nem falha.
    m5, r5, c5, st5, n5, t5 = montar_missao(x0=2.0, y0=3.5, rumo0=10.0,
                                            pois=[{"nome": "vinte", "x": 2.2, "y": 3.5, "rumo": None}])
    ok, msg = ir(m5, "vinte")
    rodar(m5, r5, c5, 30)
    d5 = math.hypot(r5.x - 2.2, r5.y - 3.5)
    check("A 20 cm do ponto: gira, anda o resto e chega (P5)",
          ok and m5.resultado and m5.resultado["ok"] and d5 < 0.15,
          f"{d5 * 100:.0f} cm — {m5.resultado and m5.resultado['texto']}")

    from slam.missao import Missao, malha_da_missao
    sem = Missao(motors=RoboSim(0, 0, 0, c), pose_source=NullPoseSource(), heading=BnoSim(robo),
                 bumper=BumperSim(robo), nav=nav, assist=None, state={}, cfg=S,
                 base_poi={"nome": "base", "x": 0, "y": 0, "rumo": 0})
    ok, msg = sem.iniciar("frente", "operador", [])
    check("Robô sem Aurora: missão indisponível", not ok and "localização" in msg
          and sem.estado()["disponivel"] is False)

    # P3 (29/09): current_*_tps fica em zero com set_speed. Nem a missão nem
    # a checagem de "robô parado" podem depender dele.
    import ast as _ast
    usos = []
    for arq in (os.path.join(_ROOT, "slam", "missao.py"), os.path.join(_ROOT, "main.py")):
        arv = _ast.parse(open(arq, encoding="utf-8").read())
        usos += [os.path.basename(arq) for n in _ast.walk(arv)
                 if isinstance(n, _ast.Attribute) and n.attr in ("current_left_tps", "current_right_tps")]
    check("Missão e 'robô parado' não usam current_*_tps (zero sem o PID)", not usos,
          ", ".join(usos))


def test_chegada_base():
    section("15. MISSÃO — chegar à base alinhado e conferir depois do giro final (30/09)")
    ESC = 0.11 / 174.0                     # o escorregar medido: 11 cm em 174°
    BASE = (3.0, 3.5, 0.0)

    # B: o robô está À FRENTE da base, virado para ela — direto, chegaria de
    # costas para o rumo da fita (giro final de ~180°).
    mis, robo, c, st, nav, tmp = montar_missao(x0=5.0, y0=3.5, rumo0=180.0, base=BASE)
    pts, _, _ = mis.planejar("base")
    aprox = (BASE[0] - S.MISSAO_APROX_BASE_M, BASE[1])
    check("Chegando torto: a rota passa pelo ponto de aproximação atrás da base",
          pts is not None and len(pts) >= 3
          and math.hypot(pts[-2][0] - aprox[0], pts[-2][1] - aprox[1]) < 0.01
          and tuple(pts[-1]) == (BASE[0], BASE[1]), f"{pts}")
    robo.escorrega_giro = ESC
    giros = []
    ult = {"rumo": robo.rumo, "fase": None}

    def mede_giro_final(t):
        m = mis.m
        if m and m.get("giro_rumo_final") is not None and ult["fase"] is None:
            ult["fase"] = robo.rumo
        if m is None and ult["fase"] is not None and not giros:
            giros.append(abs(normaliza_graus(robo.rumo - ult["fase"])))
    ir(mis, "base")
    rodar(mis, robo, c, 180, mede_giro_final)
    d = math.hypot(robo.x - BASE[0], robo.y - BASE[1])
    check("...e com o escorregar medido, chega a menos de 10 cm e alinhada (±5°)",
          mis.resultado["ok"] and d < 0.10 and abs(normaliza_graus(robo.rumo)) <= 5.0,
          f"{d * 100:.1f} cm, rumo {robo.rumo:.1f}° — {mis.resultado['texto']}")
    check("...e o giro final fica pequeno (< 30°)",
          giros and giros[0] < 30.0, f"giro final {giros[0] if giros else '?':.0f}°"
          if giros else "sem giro final medido")

    # Já alinhado atrás da base: vai direto, sem ponto extra.
    mis, robo, c, st, nav, tmp = montar_missao(x0=1.8, y0=3.5, rumo0=0.0, base=BASE)
    pts, _, _ = mis.planejar("base")
    check("Já vindo na direção da fita: rota direta (sem aproximação)",
          pts is not None and len(pts) == 2, f"{pts}")

    # Sem espaço para a aproximação (uma área em cima dela): vai direto.
    caixa = {"id": "cx", "nome": "caixa",
             "pontos": [[2.2, 3.2], [2.5, 3.2], [2.5, 3.8], [2.2, 3.8]]}
    mis, robo, c, st, nav, tmp = montar_missao(x0=5.0, y0=3.5, rumo0=180.0, base=BASE,
                                               areas=[caixa])
    pts, _, _ = mis.planejar("base")
    check("Aproximação bloqueada por área proibida → rota direta, sem atravessar a área",
          pts is not None and len(pts) == 2, f"{pts}")

    # O ponto a 60 cm na beira de uma margem (1ª prova, 30/09 12:30): usa um
    # mais perto da base, com folga.
    parede = {"id": "pw", "nome": "M4", "pontos": [[1.5, 2.8], [1.85, 2.8], [1.85, 4.2], [1.5, 4.2]]}
    mis, robo, c, st, nav, tmp = montar_missao(x0=5.0, y0=3.5, rumo0=180.0, base=BASE,
                                               areas=[parede])
    pts, _, _ = mis.planejar("base")
    check("Ponto a 60 cm sem folga da margem → usa o de 45 cm",
          pts is not None and len(pts) >= 3
          and math.hypot(pts[-2][0] - (BASE[0] - 0.45), pts[-2][1] - BASE[1]) < 0.01, f"{pts}")

    # A: sem a aproximação e escorregando MUITO no giro. Nunca pode dizer
    # "chegou" com o robô fora da tolerância.
    antigo = S.MISSAO_APROX_ALINHADO_DEG
    S.MISSAO_APROX_ALINHADO_DEG = 360.0          # desliga a B só neste teste
    try:
        for esc, rot in ((ESC, "o escorregar medido"), (ESC * 3, "3× o escorregar")):
            mis, robo, c, st, nav, tmp = montar_missao(x0=5.0, y0=3.5, rumo0=180.0, base=BASE)
            robo.escorrega_giro = esc
            ir(mis, "base")
            rodar(mis, robo, c, 240)
            d = math.hypot(robo.x - BASE[0], robo.y - BASE[1])
            # honesto: "chegou" só dentro da tolerância; fora dela, encerra
            # dizendo que não chegou ("parou perto" ou, com 3× o escorregar,
            # a correção que não aponta: cada giro desloca o robô de novo)
            honesto = (mis.resultado["ok"] and d <= S.MISSAO_CHEGADA_BASE_M + 0.02) or \
                      (not mis.resultado["ok"] and ("perto" in mis.resultado["texto"]
                                                    or "apontar" in mis.resultado["texto"]))
            check(f"Sem a B, com {rot}: confere depois do giro final e diz a verdade",
                  honesto, f"{d * 100:.1f} cm — {mis.resultado['texto']}")
        # Escorregar absurdo: a correção também escorrega. Tem que encerrar
        # dizendo a distância, e não "chegou".
        mis, robo, c, st, nav, tmp = montar_missao(x0=5.0, y0=3.5, rumo0=180.0, base=BASE)
        robo.escorrega_giro = ESC * 20
        ir(mis, "base")
        rodar(mis, robo, c, 240)
        d = math.hypot(robo.x - BASE[0], robo.y - BASE[1])
        check("Escorregando 20× o medido: a correção também escorrega → encerra 'parou perto', sem fingir",
              not mis.resultado["ok"] and "perto" in mis.resultado["texto"]
              and d > S.MISSAO_CHEGADA_BASE_M and mis.fala["grupo"] == "missao_perto",
              f"{d * 100:.1f} cm — {mis.resultado['texto']}")
    finally:
        S.MISSAO_APROX_ALINHADO_DEG = antigo


def test_malha_da_missao():
    section("16. A malha de rumo DA MISSÃO — a costura (30/09/2026)")
    from slam.missao import malha_da_missao
    from core.heading_assist import HeadingAssist
    antiga = dict(kp_pct=S.HEADING_KP_PCT, ki_pct=S.HEADING_KI_PCT,
                  max_corr_pct=S.HEADING_MAX_CORR_PCT, invert=S.HEADING_INVERT,
                  tol_pct=S.HEADING_STRAIGHT_TOL_PCT, teto_pct=S.MOTOR_MAX_POWER_PCT,
                  limite_integral=S.HEADING_INTEGRAL_MAX, trim_pct=S.HEADING_TRIM_PCT,
                  enabled=True)

    def reta(malha, erros, dt=0.02, base=12.0):
        """Roda a malha com uma sequência de erros de rumo (graus, BNO)."""
        malha.soltar()
        malha.corrigir(base, base, 0.0, True, dt)             # trava a referência em 0
        saidas = []
        for e in erros:
            saidas.append(malha.corrigir(base, base, e, True, dt))
        return saidas

    # O que o traço de 30/09 mostrou: erro subindo a 17° e ficando lá 2 s.
    subida = [17.0 * min(1.0, k / 100) for k in range(250)]
    nova = malha_da_missao(S)
    out = reta(nova, subida)
    lenta = min(min(e, d) for e, d in out)
    rapida = max(max(e, d) for e, d in out)
    check("Missão: com erro grande, a roda lenta NUNCA desce de 8% e a rápida não passa de 12%",
          lenta >= S.MISSAO_RODA_MIN_PCT - 1e-9 and rapida <= S.MISSAO_TETO_PCT + 1e-9,
          f"roda lenta {lenta:.1f}%, rápida {rapida:.1f}%")
    velha = HeadingAssist(**antiga)
    out_v = [(min(e, S.MISSAO_TETO_PCT), min(d, S.MISSAO_TETO_PCT)) for e, d in reta(velha, subida)]
    check("...e o jeito antigo (teto 15% e corte em 12% depois) levava a roda lenta a 3%",
          min(min(e, d) for e, d in out_v) <= 3.5,
          f"{min(min(e, d) for e, d in out_v):.1f}%")

    # Integração condicional: saturada por 3 s, o integral não enche.
    nova2 = malha_da_missao(S)
    reta(nova2, [17.0] * 150)
    check("Missão: saturada na direção do erro, o integral NÃO carrega",
          abs(nova2._integral) < 1.0, f"integral {nova2._integral:.1f} graus·s")
    velha2 = HeadingAssist(**antiga)
    reta(velha2, [17.0] * 150)
    check("...o jeito antigo enchia até o limite (24 graus·s = 6% sozinho)",
          abs(velha2._integral) >= S.HEADING_INTEGRAL_MAX - 1e-6, f"{velha2._integral:.1f}")

    # Depois do pico, o erro vira: quanto tempo a correção segue empurrando
    # para o lado antigo? (é o que leva o robô ao outro lado)
    def empurra_errado(malha):
        seq = [17.0] * 150 + [-3.0] * 150
        out = reta(malha, seq)
        return sum(1 for e, d in out[150:] if (d - e) > 0) * 0.02
    t_nova = empurra_errado(malha_da_missao(S))
    t_velha = empurra_errado(HeadingAssist(**antiga))
    check("Erro invertido: a correção da missão acompanha na hora; a antiga seguia empurrando",
          t_nova <= 0.1 and t_velha >= 1.0, f"missão {t_nova:.2f} s × antiga {t_velha:.2f} s")

    # A malha do JOYSTICK (Fase 3) não mudou: sem as opções novas, a saída é
    # a mesma fórmula de sempre.
    j = HeadingAssist(**antiga)
    out_j = reta(j, [5.0] * 50, base=15.0)
    integ = 5.0 * 0.02 * 50
    corr = min(S.HEADING_MAX_CORR_PCT, S.HEADING_TRIM_PCT + S.HEADING_KP_PCT * 5.0
               + S.HEADING_KI_PCT * min(integ, S.HEADING_INTEGRAL_MAX))
    esp = (15.0 - corr, 15.0 + corr)
    pico = max(esp)
    if pico > S.MOTOR_MAX_POWER_PCT:
        esp = (esp[0] - (pico - S.MOTOR_MAX_POWER_PCT), S.MOTOR_MAX_POWER_PCT)
    check("A malha do joystick (Fase 3) segue idêntica",
          abs(out_j[-1][0] - esp[0]) < 1e-6 and abs(out_j[-1][1] - esp[1]) < 1e-6,
          f"{out_j[-1]} × {esp}")


def test_pulsos_regulados():
    section("17. MISSÃO — pulsos de giro que sobem de força quando não rendem (30/09)")
    pois = [{"nome": "lado", "x": 2.0, "y": 5.3, "rumo": None}]    # 90° à esquerda

    # Piso normal: os pulsos ficam em 8%.
    mis, robo, c, st, nav, tmp = montar_missao(pois=pois)
    ir(mis, "lado")
    rodar(mis, robo, c, 60)
    h = json.loads(open(os.path.join(tmp, "missoes.jsonl"), encoding="utf-8").read().splitlines()[-1])
    check("Piso normal: chega e a força do giro NÃO sobe a ponto de virar sintoma",
          mis.resultado["ok"] and h.get("giro_pct_max") is None,
          f"{mis.resultado['texto']} · giro_pct_max={h.get('giro_pct_max')}")

    # Piso pesado: abaixo de 9,5% o robô não gira no lugar.
    mis, robo, c, st, nav, tmp = montar_missao(pois=pois)
    robo.giro_min_pct = 9.5
    ir(mis, "lado")
    rodar(mis, robo, c, 90)
    d = math.hypot(robo.x - 2.0, robo.y - 5.3)
    h = json.loads(open(os.path.join(tmp, "missoes.jsonl"), encoding="utf-8").read().splitlines()[-1])
    check("Piso pesado: o giro (piloto) vence, e a missão chega",
          mis.resultado["ok"] and d < 0.15 and (h.get("giro_pct_max") or 0) >= 10.0,
          f"{d * 100:.0f} cm — {mis.resultado['texto']} · giro_pct_max={h.get('giro_pct_max')}")
    check("...nunca acima do teto da missão (12%)", robo.maior <= S.MISSAO_TETO_PCT + 1e-9,
          f"máx {robo.maior:.1f}%")
    check("...e o histórico registra a força que o giro precisou (o sintoma não some)",
          h.get("giro_pct_max") is not None)

    # Mais pesado que o teto, num giro pequeno (vai direto aos pulsos, como o
    # acerto final de 30/09): desiste do jeito certo, dizendo até onde subiu.
    mis, robo, c, st, nav, tmp = montar_missao(
        rumo0=15.0, pois=[{"nome": "reto", "x": 4.0, "y": 3.5, "rumo": None}])
    robo.giro_min_pct = 13.0
    ir(mis, "reto")
    rodar(mis, robo, c, 120)
    check("Nem 12% vence: cancela (não retoma) e diz a força usada",
          not mis.resultado["ok"] and "força até 12%" in mis.resultado["texto"]
          and robo.maior <= S.MISSAO_TETO_PCT + 1e-9, mis.resultado["texto"])

    # Memória da força (26/10/2026): o giro seguinte começa na força que venceu.
    def forcas_de_giro(mis, robo, c, nome, seg):
        f = []
        ir(mis, nome)
        rodar(mis, robo, c, seg, lambda t: f.append(abs(robo.esq))
              if robo.esq * robo.dir < 0 else None)
        return f
    # giros pequenos (< MISSAO_PILOTO_MIN_DEG): o acerto fino continua nos pulsos
    pois_m = [{"nome": "reto", "x": 4.0, "y": 3.5, "rumo": None}]
    mis, robo, c, st, nav, tmp = montar_missao(rumo0=7.0, pois=pois_m)
    robo.giro_min_pct = 9.5
    f1 = forcas_de_giro(mis, robo, c, "reto", 90)
    check("Piso pesado, acerto fino: os pulsos sobem de 8% até vencer e a memória guarda a força",
          mis.resultado["ok"] and f1 and min(f1) < 9.5 and (mis._pulso_memo or 0) >= 9.5,
          f"pulsos {min(f1) if f1 else 0:.0f}–{max(f1) if f1 else 0:.0f}% · memória {mis._pulso_memo} · "
          f"{mis.resultado['texto']}")
    src_mis = open(os.path.join(_ROOT, "slam", "missao.py"), encoding="utf-8").read()
    check("...e o giro seguinte começa os pulsos nessa força (até o teto)",
          "self._pulso_memo or c.MISSAO_GIRO_FINO_PCT" in src_mis)
    mis, robo, c, st, nav, tmp = montar_missao(rumo0=7.0, pois=pois_m)
    forcas_de_giro(mis, robo, c, "reto", 90)
    check("Piso normal: a memória fica em 8% (não sobe à toa)",
          mis.resultado["ok"] and (mis._pulso_memo or 8.0) <= S.MISSAO_GIRO_FINO_PCT + 1e-9,
          f"memória {mis._pulso_memo} · {mis.resultado['texto']}")

    # PILOTO DE VELOCIDADE (26/10/2026): metas aprovadas pelo Prof.
    def giro_do_piloto(rumo0, poi, **sim):
        mis, robo, c, st, nav, tmp = montar_missao(
            rumo0=rumo0, pois=[{"nome": "a", "x": poi[0], "y": poi[1], "rumo": None}])
        for k, v in sim.items():
            setattr(robo, k, v)
        wmax = [0.0]
        ir(mis, "a")
        rodar(mis, robo, c, 60, lambda t: wmax.__setitem__(0, max(wmax[0], abs(math.degrees(robo.w))))
              if mis.m and mis.m.get("fase") != "reto" and mis.m.get("trecho") == 0 else None)
        return mis, robo, (mis.ultimo_giro or {}), wmax[0]
    mis, robo, g, w = giro_do_piloto(24.0, (4.0, 3.5), giro_estatico_pct=11.0)
    check("Piloto, caso P5 (soltar pede 11%, giro de 24°): ≤ 3 s, sem pulsos, sobra ≤ 3°",
          mis.resultado["ok"] and g.get("s", 99) <= 3.0 and g.get("pulsos") == 0
          and abs(g.get("sobrou", 99)) <= 3.0 and robo.maior <= S.MISSAO_TETO_PCT + 1e-9,
          f"{g} · {mis.resultado['texto']}")
    mis, robo, g, w = giro_do_piloto(0.0, (2.0, 5.3))
    check("Piloto, piso normal, 90°: ≤ 5 s, sem pulsos, sem disparar (≤ 40 °/s)",
          mis.resultado["ok"] and g.get("s", 99) <= 5.0 and g.get("pulsos") == 0 and w <= 40.0,
          f"{g} · ω máx {w:.0f}°/s")
    check("...e em piso normal a força fica perto da de sempre (≤ 10%)",
          g.get("forca_max", 99) <= 10.0, f"{g.get('forca_max')}")
    mis, robo, g, w = giro_do_piloto(0.0, (2.0, 5.3), giro_min_pct=9.5)
    check("Piloto, piso pesado o tempo todo (< 9,5% não gira), 90°: ≤ 5,5 s",
          mis.resultado["ok"] and g.get("s", 99) <= 5.5, f"{g}")
    check("Piloto é o giro padrão (pulsos só no acerto fino < 10°)",
          S.MISSAO_GIRO_PILOTO and S.MISSAO_PILOTO_MIN_DEG == 10.0)
    # 27/10/2026: saindo da base, 3 s a 12% girando 3° antes dos pulsos.
    mis, robo, c, st, nav, tmp = montar_missao(
        pois=[{"nome": "lado", "x": 2.0, "y": 5.3, "rumo": None}])
    robo.giro_preso_s = 6.0
    caiu = [None]
    ir(mis, "lado")
    rodar(mis, robo, c, 120, lambda t: caiu.__setitem__(0, t)
          if caiu[0] is None and mis.m and mis.m.get("giro_caiu_pulsos") else None)
    check("Piloto preso no teto → pulsos em ≤ 1,6 s (antes 3 s), e chega",
          caiu[0] is not None and caiu[0] <= 1.6 and mis.resultado["ok"],
          f"{caiu[0]} s · {mis.resultado['texto']}")
    # 27/10/2026: acerto fino com o piso pedindo 11%, a memória em 8%.
    def acerto(nada):
        S.MISSAO_GIRO_PULSO_NADA_DEG, antes = nada, S.MISSAO_GIRO_PULSO_NADA_DEG
        try:
            mis, robo, c, st, nav, tmp = montar_missao(pois=[{
                "nome": "a", "x": 4.0, "y": 3.5 + 2.0 * math.tan(math.radians(8)), "rumo": None}])
            robo.giro_min_pct = 10.5
            n = [0]
            ir(mis, "a")
            rodar(mis, robo, c, 60, lambda t: n.__setitem__(0, max(n[0], mis.m.get("pulsos", 0)))
                  if mis.m and mis.m.get("trecho") == 0 else None)
        finally:
            S.MISSAO_GIRO_PULSO_NADA_DEG = antes
        return mis, n[0]
    mis0, n0 = acerto(0.0)
    mis, n = acerto(S.MISSAO_GIRO_PULSO_NADA_DEG)
    check("Acerto fino pesado (8% → 11%): pulso curto que não rende também sobe a força",
          mis.resultado["ok"] and n < n0,
          f"pulsos {n} (antes {n0}) · {mis.resultado['texto']}")

    test_giro_robo2()


def test_giro_robo2():
    """ROBÔ 2 (17/11/2026): leve, a 8% contínuo girou 153° num alvo de 90°.
    O giro da missão ganha ajustes por robô no /etc/frota.conf."""
    section("11b. GIRO POR ROBÔ — o robô 2 de mentira (bancada de 17/11)")
    import subprocess

    def bancada(p, g2, para_em):
        c = Relogio()
        r = RoboSim(0.0, 0.0, 0.0, c)
        r.vel, r.giro2, r.assimetria = vel_robo2, g2, 1.0
        t = 0.0
        while -r.rumo < para_em and t < 10.0:
            r.set_speed(p, -p)
            r.passo(0.01)
            t += 0.01
        a0 = -r.rumo
        r.stop()
        for _ in range(300):
            r.passo(0.01)
        return -r.rumo - a0, -r.rumo
    for nome, g2 in (("seco", GIRO2_SECO), ("viscoso", GIRO2_VISCOSO)):
        i8, _ = bancada(8.0, g2, 85.0)
        i5, _ = bancada(5.0, g2, 85.0)
        _, fim = bancada(5.0, g2, 65.0)
        check(f"Robô 2 de mentira ({nome}) imita a bancada: 8% → inércia 67° (±10), "
              f"5% → 26° (±5), 5% parando 25° antes → 90° (±5)",
              abs(i8 - 67) <= 10 and abs(i5 - 26) <= 5 and abs(fim - 90) <= 5,
              f"{i8:.0f}° · {i5:.0f}° · {fim:.0f}°")

    ROBO2 = {"MISSAO_PILOTO_PCT_INICIAL": 5.0, "MISSAO_GIRO_PCT": 5.0,
             "MISSAO_GIRO_FINO_PCT": 5.0, "MISSAO_PILOTO_INERCIA_S": 0.6}

    def giro(g2, rumo0, poi, cfg):
        antes = {k: getattr(S, k) for k in cfg}
        for k, v in cfg.items():
            setattr(S, k, v)
        try:
            mis, robo, c, st, nav, tmp = montar_missao(
                rumo0=rumo0, pois=[{"nome": "a", "x": poi[0], "y": poi[1], "rumo": None}])
            robo.vel, robo.giro2 = vel_robo2, g2
            w, u0 = [0.0], [None]

            def durante(t):
                if mis.m and mis.m.get("fase") != "reto" and mis.m.get("trecho") == 0:
                    w[0] = max(w[0], abs(math.degrees(robo.w)))
                    if u0[0] is None and robo.esq * robo.dir < 0:
                        u0[0] = abs(robo.esq)
            ir(mis, "a")
            rodar(mis, robo, c, 60, durante)
            return mis, (mis.ultimo_giro or {}), w[0], u0[0]
        finally:
            for k, v in antes.items():
                setattr(S, k, v)

    mis, g, w, u0 = giro(GIRO2_VISCOSO, 0.0, (2.0, 5.3), {})
    check("Com os ajustes do robô 1, o robô 2 (viscoso) passa do ponto e não chega — "
          "por isso os ajustes por robô", not mis.resultado["ok"], mis.resultado["texto"])
    casos = (("90° à esquerda", 0.0, (2.0, 5.3), 5.0), ("90° à direita", 0.0, (2.0, 1.7), 5.0),
             ("180°", 180.0, (4.0, 3.5), 8.0), ("12°", 12.0, (4.0, 3.5), 3.0))
    for nome, g2 in (("seco", GIRO2_SECO), ("viscoso", GIRO2_VISCOSO)):
        for caso, r0, poi, tmax in casos:
            mis, g, w, u0 = giro(g2, r0, poi, ROBO2)
            check(f"Robô 2 ({nome}), ajustes dele, {caso}: chega, sobra ≤ 5°, ≤ {tmax:.0f} s, "
                  f"≤ 1 pulso, larga a 5% (sem tranco), ≤ 45 °/s, força ≤ 7%",
                  mis.resultado["ok"] and abs(g.get("sobrou", 99)) <= 5.0
                  and g.get("s", 99) <= tmax and g.get("pulsos", 99) <= 1
                  and u0 is not None and u0 <= 5.0 + 1e-9 and w <= 45.0
                  and g.get("forca_max", 99) <= 7.0,
                  f"{ {k: round(v, 1) for k, v in g.items()} } · ω {w:.0f}°/s · largada {u0}% · "
                  f"{mis.resultado['texto']}")

    def ler(env):
        cod = ("import config.settings as S; print(S.MISSAO_GIRO_PCT, S.MISSAO_GIRO_FINO_PCT, "
               "S.MISSAO_PILOTO_PCT_INICIAL, S.MISSAO_PILOTO_INERCIA_S)")
        e = {k: v for k, v in os.environ.items() if not k.startswith("FROTA_")}
        e.update(env)
        r = subprocess.run([sys.executable, "-c", cod], cwd=_ROOT, env=e,
                           capture_output=True, text=True, timeout=60)
        return r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-200:]
    check("Sem nada no frota.conf, o giro é o do robô 1 (8%, 8%, 8%, 0,45 s)",
          ler({}) == "8.0 8.0 8.0 0.45", ler({}))
    r2 = ler({"FROTA_GIRO_PCT": "5", "FROTA_GIRO_FINO_PCT": "5",
              "FROTA_PILOTO_PCT_INICIAL": "5", "FROTA_PILOTO_INERCIA_S": "0.6"})
    check("FROTA_GIRO_PCT/_FINO_PCT/FROTA_PILOTO_PCT_INICIAL/_INERCIA_S mudam só este robô",
          r2 == "5.0 5.0 5.0 0.6", r2)
    r3 = ler({"FROTA_GIRO_PCT": "20", "FROTA_GIRO_FINO_PCT": "20", "FROTA_PILOTO_PCT_INICIAL": "20"})
    check("...e nunca passam do teto da missão (12%)", r3.startswith("12.0 12.0 12.0"), r3)

    # 25/11/2026: a CHEGADA do robô 2. A 8% ele anda 23–28 cm/s (bancada das
    # 15:19) e o freio da chegada age uma vez só: o robô 2 re-embalava e
    # chegava à base a ~30 cm/s, deslizando 21 cm. Com a chegada a 5% e o piso
    # das rodas a 5% (FROTA_APROX_PCT / FROTA_RODA_MIN_PCT), chega devagar.
    def chegada_r2(cfg):
        antes = {k: getattr(S, k) for k in cfg}
        for k, v in cfg.items():
            setattr(S, k, v)
        try:
            mis, robo, c, st, nav, tmp = montar_missao(
                pois=[{"nome": "frente3", "x": 5.0, "y": 3.5, "rumo": None}])
            robo.vel, robo.giro2 = vel_robo2, GIRO2_SECO
            vfim = []

            def durante(t):
                if mis.m and mis.m.get("fase") in ("reto", "freio") and 0 < (mis.m.get("falta") or 9) < 0.15:
                    vfim.append(robo.v)
            ir(mis, "frente3")
            rodar(mis, robo, c, 60, durante)
            for _ in range(150):
                robo.passo(0.02); c.anda(0.02)
            return mis, max(vfim or [0.0]) * 100, math.hypot(robo.x - 5.0, robo.y - 3.5) * 100
        finally:
            for k, v in antes.items():
                setattr(S, k, v)
    _, v8, d8 = chegada_r2(dict(ROBO2, MISSAO_APROX_PCT=8.0, MISSAO_RODA_MIN_PCT=8.0))
    m5, v5, d5 = chegada_r2(dict(ROBO2, MISSAO_APROX_PCT=5.0, MISSAO_RODA_MIN_PCT=5.0))
    check("Robô 2 chegando a 8% (o de antes): chega aos últimos 15 cm acima de 17 cm/s",
          v8 > 17.0, f"{v8:.0f} cm/s, parou a {d8:.1f} cm")
    check("Robô 2 com chegada e piso a 5%: últimos 15 cm a ≤ 14 cm/s e para a ≤ 10 cm do ponto",
          m5.resultado["ok"] and v5 <= 14.0 and d5 <= 10.0,
          f"{v5:.0f} cm/s, parou a {d5:.1f} cm · {m5.resultado['texto']}")
    def ler_piso(env):
        cod = "import config.settings as S; print(S.MISSAO_RODA_MIN_PCT, S.MISSAO_APROX_PCT)"
        e = {k: v for k, v in os.environ.items() if not k.startswith("FROTA_")}
        e.update(env)
        r = subprocess.run([sys.executable, "-c", cod], cwd=_ROOT, env=e,
                           capture_output=True, text=True, timeout=60)
        return r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-200:]
    check("Sem nada no frota.conf, piso das rodas e chegada são os do robô 1 (8%, 8%)",
          ler_piso({}) == "8.0 8.0", ler_piso({}))
    p2 = ler_piso({"FROTA_RODA_MIN_PCT": "5", "FROTA_APROX_PCT": "5"})
    check("FROTA_RODA_MIN_PCT e FROTA_APROX_PCT mudam só este robô (5%, 5%)", p2 == "5.0 5.0", p2)
    p3 = ler_piso({"FROTA_RODA_MIN_PCT": "1"})
    check("...e o piso nunca fica abaixo de 3% (a roda parava e o robô costurava, 30/09)",
          p3.startswith("3.0"), p3)

    # PORTA (27/10/2026): vão de 85 cm numa parede de 20 cm (maker-corredor).
    PORTA = {"nome": "Porta 1", "a": [5.1, 3.075], "b": [5.1, 3.925]}
    LADO = [{"nome": "lado", "x": 7.0, "y": 3.5, "rumo": None}]
    mis, robo, c, st, nav, tmp = montar_missao(pois=LADO, parede_porta=True)
    pts, mot = nav.planejador().planejar((2.0, 3.5), (7.0, 3.5))
    check("Porta: sem a porta desenhada, 85 cm com margem de 50 cm não passa",
          pts is None, mot)
    mis, robo, c, st, nav, tmp = montar_missao(pois=LADO, parede_porta=True, portas=[PORTA])
    pl_ = nav.planejador()
    pts, mot = pl_.planejar((2.0, 3.5), (7.0, 3.5))
    no_vao = [q for q in (pts or [])[1:-1] if 4.45 < q[0] < 5.75]
    check("Porta: com a porta, a rota passa reta pelo eixo (ponto 75 cm antes e depois, sem giro no vão)",
          pts is not None and any(abs(q[0] - 4.35) < 0.01 and abs(q[1] - 3.5) < 0.01 for q in pts)
          and any(abs(q[0] - 5.85) < 0.01 and abs(q[1] - 3.5) < 0.01 for q in pts) and not no_vao,
          f"{mot} {[tuple(round(v, 2) for v in q) for q in pts or []]}")
    check("Porta: a missão aceita cada trecho que o planejador fez (mesma regra, 28/10)",
          pts is not None and all(mis._reta_livre(pl_, a, b) for a, b in zip(pts, pts[1:])))
    check("Porta: as manchas de parede dentro do vão saem da planta da rota",
          not pl_.bloqueio[pl_.pl.celula(5.1, 3.5)] and pl_.passavel(5.1, 3.55))
    lat, vel = [], []
    def na_porta_(t):
        if 4.9 < robo.x < 5.3:
            lat.append(abs(robo.y - 3.5)); vel.append((abs(robo.esq) + abs(robo.dir)) / 2)
    ir(mis, "lado")
    rodar(mis, robo, c, 120, na_porta_)
    d = math.hypot(robo.x - 7.0, robo.y - 3.5)
    check("Porta: a missão atravessa e chega (vigia e bumper não cancelam no vão)",
          mis.resultado["ok"] and d < 0.15, f"{d * 100:.0f} cm · {mis.resultado['texto']}")
    # 09/11: no vão, força de aproximação (e a que sobe, se empacar)
    check("Porta: no vão, o centro fica a ≤ 10 cm do eixo e a força fica abaixo do teto",
          lat and max(lat) <= 0.10 and sum(vel) / len(vel) < S.MISSAO_TETO_PCT,
          f"desvio máx {max(lat or [0]) * 100:.1f} cm · força média {sum(vel or [0]) / max(len(vel), 1):.1f}%")
    # 28/10/2026: o bumper de 12 cm na porta foi desfeito (o robô encostou de
    # frente na folha). Na zona da porta, 20 cm: o planejador deixa ≥ 25 cm.
    def folha(dist):
        CANTO = [{"nome": "canto", "x": 5.85, "y": 5.0, "rumo": None}]
        mf, rf, cf, sf, nf, tf = montar_missao(pois=CANTO, parede_porta=True, portas=[PORTA])
        pts_, _, _ = mf.planejar("canto")
        def ver(t):
            # a folha "vista" só chegando e parado no ponto depois da porta
            rf.perto_m = dist if 5.6 < rf.x < 5.95 and abs(rf.y - 3.5) < 0.40 else None
        ir(mf, "canto")
        rodar(mf, rf, cf, 150, ver)
        return mf, pts_
    mf, _ = folha(0.15)
    check("Porta: algo a 15 cm do C1 chegando ao ponto da porta: para e espera (bumper de 20 cm na porta)",
          mf.ativa and esperando(mf), mf.resultado and mf.resultado["texto"])
    # 28/10/2026, opção A "chegar pelo eixo": na volta da P3-corredor1 o robô
    # chegou DE LADO ao ponto da porta e parou 7–11 cm fora do eixo; a
    # travessia foi recusada e o replanejamento devolveu o mesmo ponto 3 vezes.
    pa, ma = pl_.planejar((4.4, 5.2), (7.0, 3.5))
    k_ = next((k for k, q in enumerate(pa or []) if math.dist(q, (4.35, 3.5)) < 0.01), None)
    check("Porta: vindo de lado, a rota chega ao ponto da porta ao longo do eixo (ponto 20–40 cm atrás)",
          k_ is not None and k_ >= 2 and abs(pa[k_ - 1][1] - 3.5) < 0.01
          and 0.19 < 4.35 - pa[k_ - 1][0] < 0.41,
          f"{ma} {[tuple(round(v, 2) for v in q) for q in pa or []]}")
    mo, ro, co, so, no_, to = montar_missao(x0=4.42, y0=3.59, rumo0=-90.0, pois=LADO,
                                            parede_porta=True, portas=[PORTA])
    ir(mo, "lado")
    rodar(mo, ro, co, 150)
    check("Porta: parado 9 cm fora do eixo no ponto da porta, a missão ainda atravessa",
          mo.resultado and mo.resultado["ok"], mo.resultado and mo.resultado["texto"])
    # 28/10/2026, 16:52, opção A "seguir a linha": largou 4 cm fora do eixo e
    # 3° torto, a malha passou do ponto (7° em 1 s) e a mira no PONTO final o
    # levou a 13 cm do eixo no vão. Agora segue a LINHA da porta.
    # O de mentira corrige o rumo mais depressa que o robô 1 (a 8%, com a
    # outra roda no teto): nenhum tranco aqui leva aos 13 cm da bancada. Este
    # (18°/s por 1,5 s) separa: a mira antiga sai 6,3 cm; seguindo a linha, 4.
    mt, rt, ct, st_, nt, tt = montar_missao(x0=4.36, y0=3.46, rumo0=3.0, pois=LADO,
                                            parede_porta=True, portas=[PORTA])
    lat_t = []

    def tranco(t):
        if (mt.m and mt.m.get("fase") == "reto" and rt.x < 4.5 and abs(rt.y - 3.5) < 0.10
                and getattr(rt, "tranco", None) is None):
            rt.tranco = [-18.0, 1.5]
        if 4.6 < rt.x < 5.6:
            lat_t.append(abs(rt.y - 3.5))
    ir(mt, "lado")
    rodar(mt, rt, ct, 150, tranco)
    check("Porta: largando 4 cm fora e 3° torto, com tranco de rumo, segue a linha (≤ 5 cm no vão) e chega",
          mt.resultado and mt.resultado["ok"] and lat_t and max(lat_t) <= 0.05,
          f"desvio máx no vão {max(lat_t or [0]) * 100:.1f} cm · "
          f"{mt.resultado and mt.resultado['texto']}")
    # 28/10/2026, 17:27, opção A "força que sobe": parou na junção de pisos
    # da porta com as duas rodas a 8% e cancelou "sem avanço".
    md, rd, cd, sd, nd, td = montar_missao(pois=LADO, parede_porta=True, portas=[PORTA])
    # A RAMPINHA (18:15–18:22): 43 cm subindo (8% não vence), 43 descendo.
    # o que o traço real mostra: o ressalto onde o rodízio encontra a rampa
    # só passa com força média ≥ 10,5% (a 11% ainda ficou 0,5 s parado,
    # partindo devagar); na rampa a 12% andou ~15 cm/s (21,7 no plano)
    rd.degrau = {"x": (4.88, 4.91), "pct": 10.5, "rampa": (4.88, 5.74), "vmenos": 0.07,
                 "vmais": 0.10}
    forca_d, vel_d, parado_d = [], [], [0.0]

    def depois(t):
        if 5.6 < rd.x < 5.8:
            forca_d.append((rd.esq + rd.dir) / 2)
        if 5.76 < rd.x < 5.84 and md.m and md.m.get("fase") == "reto":
            vel_d.append(rd.v)
        if 4.88 <= rd.x <= 5.74 and rd.esq > 0 and abs(rd.v) < 0.02:
            parado_d[0] += 0.02
    ir(md, "lado")
    rodar(md, rd, cd, 150, depois)
    check("Porta: na rampinha (8% não vence), passa e chega",
          md.resultado and md.resultado["ok"],
          f"força média depois {sum(forca_d or [0]) / max(len(forca_d), 1):.1f}% · "
          f"{md.resultado and md.resultado['texto']}")
    # 09/11: passada a rampa, a força que subiu para vencê-la sai na hora e o
    # freio da porta tira o embalo (na porta de verdade, 15:10, o robô embalou
    # para o batente). 0,9 s: ver que parou (janela de 0,4 s — com 0,2 o robô
    # real acusava "sem andar" no plano, 09/11 18:40) e subir de 8% aos 10,5%
    # do ressalto, 1% a cada 0,12 s. Com a travessia forte de 28/10 (largava a
    # 11%) eram ≤ 0,5 s; ela saiu com a força fixa por robô (09/11). Este robô
    # de mentira é o de 22/09 (a 8% na rampa quase para); o de 75 mm anda 12 cm/s.
    check("Porta: subindo a rampinha não fica quase parado (≤ 0,9 s) e, passada a rampa, não embala (≤ freio + 2 cm/s)",
          round(parado_d[0], 2) <= 0.9 and vel_d
          and max(vel_d) <= S.MISSAO_VEL_APROX_MS + S.MISSAO_VEL_FREIO_MS + 0.02,
          f"quase parado {parado_d[0]:.2f} s · velocidade nos últimos cm até "
          f"{max(vel_d or [0]) * 100:.1f} cm/s")
    # e DESCENDO (saindo da sala): rápido demais, a força volta a 8% na hora
    VOLTA = [{"nome": "volta", "x": 2.0, "y": 3.5, "rumo": None}]
    mv, rv, cv, sv, nv, tv = montar_missao(x0=7.0, y0=3.5, rumo0=180.0, pois=VOLTA,
                                           parede_porta=True, portas=[PORTA])
    rv.degrau = dict(rd.degrau)
    vmax_v, forca_v = [0.0], []

    def descendo(t):
        if 4.88 <= rv.x <= 5.74 and mv.m and mv.m.get("fase") == "reto":
            vmax_v[0] = max(vmax_v[0], rv.v)
            forca_v.append((rv.esq + rv.dir) / 2)
    ir(mv, "volta")
    rodar(mv, rv, cv, 150, descendo)
    check("Porta: descendo a rampinha, a travessia forte se desfaz (força ≤ 9%, ≤ 25 cm/s) e chega",
          mv.resultado and mv.resultado["ok"] and forca_v and sum(forca_v) / len(forca_v) <= 9.0
          and vmax_v[0] <= 0.25,
          f"força média na rampa {sum(forca_v or [0]) / max(len(forca_v), 1):.1f}% · até "
          f"{vmax_v[0] * 100:.0f} cm/s · {mv.resultado and mv.resultado['texto']}")
    # 18:14: no ponto 40 cm atrás da porta, o giro escorrega e o ponto da
    # (o de mentira NÃO repete o cancelamento — a mira antiga também passa
    # aqui; fica como robustez da chegada pela linha)
    # porta, perto, muda de direção: 3 acertos e cancelou. Na chegada pelo
    # eixo o robô segue a LINHA.
    me, re_, ce, se_, ne, te = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=LADO,
                                             parede_porta=True, portas=[PORTA])
    re_.escorrega_giro = 0.0009
    ir(me, "lado")
    rodar(me, re_, ce, 150)
    check("Porta: com o giro escorregando no ponto atrás da porta, a chegada pela linha atravessa",
          me.resultado and me.resultado["ok"], me.resultado and me.resultado["texto"])
    # 11/11, 19:30 (volta da P3, entrando na sala): a travessia termina num
    # PIVÔ a 60 cm da porta, ainda na zona dela. Ali o freio da chegada não
    # era chamado (na zona da porta "chegando" é falso): passada a soleira o
    # robô veio a 22–35 cm/s e parou ~20 cm além do ponto do pivô. Agora o
    # freio age também na zona da porta, nos últimos MISSAO_APROX_M, com a
    # rampinha desligada, e depois dele a rampinha não religa (religada, o
    # embalava de novo até o pivô). Como no real: o ressalto da soleira na
    # linha da porta e, passado ele, a descida de 43 cm da rampinha medida
    # (28/10, +10 cm/s) para dentro da sala, onde o de mentira EMBALA e só
    # perde o embalo devagar (pouco atrito). Sem o freio: 18,5 cm/s no pivô;
    # com ele, ~16 (freia no meio da descida e o resto dela ainda embala um
    # pouco; o freio age uma vez por trecho). A régua é o próprio freio.
    PIVO = [{"nome": "pivo", "x": 5.85, "y": 2.0, "rumo": None}]
    mp, rp, cp, sp, np_, tp = montar_missao(pois=PIVO, parede_porta=True, portas=[PORTA])
    rp.degrau = {"x": (5.08, 5.11), "pct": 10.5, "rampa": (5.11, 5.54), "vmenos": 0.0,
                 "vmais": 0.10, "desce_x": True}
    rp.tau_embalo = 8.0
    fim_p, freadas_p = [], [0]

    def ver_p(t):
        m_ = mp.m
        if not m_ or m_.get("fase") not in ("reto", "freio"):
            return
        # o trecho da travessia: depois do vão, antes de virar para o sul
        if rp.x > 5.3 and rp.y > 3.0:
            freadas_p[0] = max(freadas_p[0], m_.get("freadas") or 0)
            if 0 < (m_.get("falta") or 9) < 0.15:
                fim_p.append(rp.v)
    ir(mp, "pivo")
    rodar(mp, rp, cp, 150, ver_p)
    check("Porta: a travessia que termina num pivô ainda na zona da porta freia na chegada "
          "(últimos 15 cm abaixo do limite do freio) e chega",
          mp.resultado and mp.resultado["ok"] and freadas_p[0] >= 1 and fim_p
          and max(fim_p) <= S.MISSAO_VEL_APROX_MS + S.MISSAO_VEL_FREIO_MS,
          f"freadas {freadas_p[0]} · até {max(fim_p or [0]) * 100:.1f} cm/s · "
          f"{mp.resultado and mp.resultado['texto']}")
    # 12/11, 18:23 (e 11/11 19:29, 12/11 17:45): a travessia passa 4–8 cm
    # fora do centro do vão (folga do pivô) e, para esse lado, a faixa da
    # porta deixava 2 cm; o robô parava 4–6 cm ali e "a reta até o próximo
    # ponto cruza a margem" replanejava. Seguindo a linha, a conferência é do
    # EIXO (ele volta para cima do eixo andando), com até 8 cm de lado.
    from sensors.pose_source import Pose as _Pose
    plan_e = nav.planejador()
    eixo = ((4.35, 3.57), (5.85, 3.57))
    q5 = _Pose(4.42, 3.62, 0.0, 0.0)
    q16 = _Pose(4.42, 3.73, 0.0, 0.0)
    reta_antiga = plan_e.reta_passavel((q5.x_m, q5.y_m), eixo[1])
    check("Porta: eixo 7 cm fora do centro e o robô 5 cm de lado (onde a reta antiga falha) → "
          "segue a linha, sem replanejar",
          not reta_antiga and mt._caminho_livre(plan_e, q5, eixo[1], eixo),
          f"reta antiga {'passa' if reta_antiga else 'falha'}")
    check("Porta: 16 cm de lado do eixo (além de MISSAO_PORTA_LARGADA_LADO_M) → confere a reta, como antes",
          mt._caminho_livre(plan_e, q16, eixo[1], eixo)
          == plan_e.reta_passavel((q16.x_m, q16.y_m), eixo[1]))
    # O CAMINHO INTEIRO (12/11, 18:50 — o teste acima só olhava a partida, e
    # a conferência no FIM do trecho anterior tinha ficado na reta): o giro
    # no ponto de aproximação tira o robô ~21 cm do lugar; ele anda os 40 cm
    # até o ponto da porta pela linha, chega lá de lado e atravessa SEM
    # replanejar. Eixo 7 cm fora do centro, como no maker-corredor.
    PTS_E = [(3.95, 3.57), (4.35, 3.57), (5.85, 3.57), (7.0, 3.57)]
    mc, rc, cc, sc, nc, tc = montar_missao(x0=3.95, y0=3.75, rumo0=0.0, pois=[
        {"nome": "lado", "x": 7.0, "y": 3.57, "rumo": None}], parede_porta=True, portas=[PORTA])
    _orig_pl = mc.planejar
    mc.planejar = lambda nome: (PTS_E,) + tuple(_orig_pl(nome)[1:])
    mc.iniciar("lado", "operador", [list(q) for q in PTS_E])
    ev_c = {"lado": None, "replanos": 0, "folga": 9.0}

    def ver_c(t):
        m_ = mc.m
        if not m_:
            return
        if m_.get("trecho") == 1 and ev_c["lado"] is None:
            ev_c["lado"] = rc.y - 3.57
        ev_c["replanos"] = max(ev_c["replanos"], m_.get("replanos") or 0)
        if m_.get("fase") == "reto" and 4.5 < rc.x < 5.7:
            ev_c["folga"] = min(ev_c["folga"], nc.planejador().folga(rc.x, rc.y))
    rodar(mc, rc, cc, 120, ver_c)
    check("Porta: largando 18 cm de lado no ponto de aproximação, chega de lado ao ponto da porta "
          "e atravessa sem replanejar (o centro a ≥ 30 cm do batente)",
          mc.resultado and mc.resultado["ok"] and ev_c["replanos"] == 0
          and (ev_c["lado"] or 0) > 0.04 and ev_c["folga"] >= 0.30,
          f"de lado no ponto da porta {(ev_c['lado'] or 0) * 100:.1f} cm · replanos {ev_c['replanos']} · "
          f"folga mín {ev_c['folga'] * 100:.0f} cm · {mc.resultado and mc.resultado['texto']}")
    ok_, r_ = nav.salvar({"mapa_sha256": nav.mapa_sha256, "areas": [], "pois": LADO,
                          "portas": [{"nome": "Estreita", "a": [5.1, 3.2], "b": [5.1, 3.85]}]},
                         "operador", nav.carregar()["versao"])
    check("Porta: vão de 65 cm é recusado ao salvar (estreita demais para o robô)",
          not ok_ and any("estreita demais" in e for e in r_), str(r_))

    # 28/10/2026, opção A "curva na porta": o CANTO da sala. Girar parado no
    # ponto da porta varre 36,6 cm e encosta na parede da folha; o planejador
    # escolhe GIRAR SOBRE UMA RODA e o corpo passa com folga, ida e volta.
    from slam.corpo import Corpo, CORPO_FOLGA_M
    SALA = [{"nome": "sala", "x": 4.4, "y": 5.2, "rumo": None},
            {"nome": "fora", "x": 7.0, "y": 3.5, "rumo": None}]
    mc, rc, cc, sc, nc, tc = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                           parede_porta=True, portas=[PORTA], canto=True)
    plc = nc.planejador()
    corpo = plc.corpo()
    # 28/10 (pivô) — conferido com a CURVA desligada; a curva (29/10) vem depois
    import slam.planejador as _P
    _raios = _P.CURVA_RAIOS_M
    _P.CURVA_RAIOS_M = ()
    ida, mot_i = plc.planejar((4.4, 5.2), (7.0, 3.5))
    volta, mot_v = plc.planejar((7.0, 3.5), (4.4, 5.2))
    piv_i = [k for k in range(len(ida or []) - 1) if plc.pivo(ida[k], ida[k + 1])]
    piv_v = [k for k in range(len(volta or []) - 1) if plc.pivo(volta[k], volta[k + 1])]
    g0 = plc.portas[0]
    giro_parado = corpo.giro(*g0["lados"][1], -90.0, 0.0)
    check("Canto: a parede onde a folha encosta FICA na planta da rota (28/10: a limpeza "
          "do giro da folha a apagava e o robô encostou)",
          plc.bloqueio[plc.pl.celula(4.5, 3.12)] and plc.bloqueio[plc.pl.celula(4.95, 3.12)])
    check("Canto: girar parado no ponto da porta encostaria (o corpo não cabe)",
          giro_parado < CORPO_FOLGA_M, f"folga do corpo {giro_parado * 100:.0f} cm")
    check("Canto, sem a curva: ida e volta planejadas com um giro sobre uma roda do lado do canto",
          ida is not None and volta is not None and len(piv_i) == 1 and len(piv_v) == 1,
          f"{mot_i} {mot_v} {[tuple(round(v, 2) for v in q) for q in ida or []]} "
          f"{[tuple(round(v, 2) for v in q) for q in volta or []]}")
    folgas, fases = [], set()

    def corpo_(t):
        folgas.append(corpo.distancia(rc.x, rc.y, rc.rumo))
        if mc.m:
            fases.add(mc.m.get("fase"))
    ir(mc, "fora")
    rodar(mc, rc, cc, 200, corpo_)
    ok_i, txt_i, min_i = mc.resultado and mc.resultado["ok"], mc.resultado and mc.resultado["texto"], min(folgas)
    folgas.clear()
    ir(mc, "sala")
    rodar(mc, rc, cc, 200, corpo_)
    check("Canto, sem a curva: a missão vai e volta pela porta com o pivô, e o corpo nunca encosta",
          ok_i and mc.resultado["ok"] and "pivo" in fases and min(min_i, min(folgas)) > 0.0,
          f"ida: {txt_i}, corpo a {min_i * 100:.1f} cm · volta: {mc.resultado['texto']}, "
          f"corpo a {min(folgas) * 100:.1f} cm")
    _P.CURVA_RAIOS_M = _raios
    # 28/10, 12:16 e 12:22: replanejar dentro do loop de 50 Hz levou segundos e
    # o watchdog do systemd reiniciou o serviço. Agora a conta sai numa thread.
    import time as _t
    mr, rr, cr, sr, nr, tr = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                           parede_porta=True, portas=[PORTA], canto=True)
    mr._replano_em_thread = True
    plr = nr.planejador()
    lento = plr.planejar

    def planejar_lento(*a, **k):
        _t.sleep(0.6)
        return lento(*a, **k)
    ir(mr, "fora")
    rodar(mr, rr, cr, 3.0)
    plr.planejar = planejar_lento
    mr._replanejar(mr.pose.pose_valida(), "teste")
    pior, parado, fases_r = 0.0, True, set()
    for _k in range(150):
        t0 = _t.perf_counter()
        rr.passo(0.02); cr.anda(0.02); mr.tick(0.02)
        pior = max(pior, _t.perf_counter() - t0)
        fases_r.add(mr.m.get("fase") if mr.m else None)
        if mr.m and mr.m.get("fase") == "planejando":
            parado = parado and rr.esq == 0 and rr.dir == 0
        _t.sleep(0.01)
    plr.planejar = lento
    check("Replanejar não trava o loop: a rota sai numa thread, o robô espera parado e segue",
          # dentro do loop seriam ≥ 600 ms (o sleep acima); na thread, 40–60 ms
          # no PC, mas a thread disputa o GIL e numa bateria carregada deu 234
          # (28/10): o limite separa os dois sem oscilar
          pior < 0.3 and parado and "planejando" in fases_r and mr.ativa
          and mr.m.get("fase") != "planejando",
          f"tick mais lento {pior * 1000:.0f} ms · fases {sorted(str(f) for f in fases_r)}")

    # pivô sem render (roda presa): sobe a força e, no teto, cancela parado
    _P.CURVA_RAIOS_M = ()
    mp, rp, cp, sp, np_, tp = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                            parede_porta=True, portas=[PORTA], canto=True)

    def trava(t):
        if mp.m and mp.m.get("fase") == "pivo":
            rp.rodas_no_ar = True
    ir(mp, "fora")
    rodar(mp, rp, cp, 200, trava)
    check("Canto: pivô que não gira sobe a força e cancela ('sem avanço no pivô')",
          mp.resultado and not mp.resultado["ok"] and "pivô" in mp.resultado["texto"],
          mp.resultado and mp.resultado["texto"])
    _P.CURVA_RAIOS_M = _raios

    # ─── A CURVA NA PORTA (29/10/2026) ───
    # No mesmo canto: reto → curva → travessia, sem parar na zona da porta
    # (parar ali é que replanejava e travava na rampinha, 28/10).
    from slam.corpo import pose_arco
    # (com 50 cm a curva não cabe neste canto: o pivô é o caminho, abaixo)
    mw, rw, cw, sw, nw, tw = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                           parede_porta=True, portas=[PORTA], canto=True)
    ir(mw, "fora")
    rodar(mw, rw, cw, 200)
    check("Canto com o corpo de 50 cm: a curva não cabe, chega pelo pivô",
          mw.resultado and mw.resultado["ok"], mw.resultado and mw.resultado["texto"])
    _meia = corpo_largura(0.21)                  # a mecânica da curva, no canto de 42
    mk, rk, ck, sk, nk, tk = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                           parede_porta=True, portas=[PORTA], canto=True)
    plk = nk.planejador()
    corpo_k = plk.corpo()
    ida, mot_i = plk.planejar((4.4, 5.2), (7.0, 3.5))
    volta, mot_v = plk.planejar((7.0, 3.5), (4.4, 5.2))
    cur_i = [plk.curva(ida[k], ida[k + 1]) for k in range(len(ida or []) - 1)]
    cur_v = [plk.curva(volta[k], volta[k + 1]) for k in range(len(volta or []) - 1)]
    cur_i = [(k, c_) for k, c_ in enumerate(cur_i) if c_]
    cur_v = [(k, c_) for k, c_ in enumerate(cur_v) if c_]
    check("Curva: ida e volta pelo canto planejadas com UMA curva cada, sem pivô",
          ida is not None and volta is not None and len(cur_i) == 1 and len(cur_v) == 1
          and not any(plk.pivo(ida[k], ida[k + 1]) for k in range(len(ida) - 1)),
          f"{mot_i} {mot_v} {cur_i} {cur_v}")
    if cur_i:
        k, c_ = cur_i[0]
        fim = pose_arco(*ida[k], c_["rumo0"], c_["giro"], c_["raio"])
        h_porta = math.degrees(math.atan2(ida[k + 2][1] - ida[k + 1][1], ida[k + 2][0] - ida[k + 1][0]))
        h_chega = math.degrees(math.atan2(ida[k][1] - ida[k - 1][1], ida[k][0] - ida[k - 1][0]))
        check("Curva: tangente à reta que chega e ao eixo da porta (emenda sem parar)",
              math.dist(fim[:2], ida[k + 1]) < 0.01 and abs(normaliza_graus(fim[2] - h_porta)) < 1.0
              and abs(normaliza_graus(c_["rumo0"] - h_chega)) < 2.0,
              f"fim {tuple(round(v, 3) for v in fim)} × {ida[k + 1]}, rumos {c_['rumo0']:.1f}/{h_chega:.1f}")
        check("Curva: o corpo inteiro na curva planejada fica ≥ 5 cm + erro de execução",
              corpo_k.arco(*ida[k], c_["rumo0"], c_["giro"], c_["raio"]) - _P.CURVA_ERRO_M >= CORPO_FOLGA_M,
              f"{corpo_k.arco(*ida[k], c_['rumo0'], c_['giro'], c_['raio']) * 100:.1f} cm")
    for destino, nome in (("fora", "ida"), ("sala", "volta")):
        folgas_k, fases_k, cmds = [], [], []
        parado_zona = [0.0]
        rumo_vao = []                            # rumo ao entrar no vão, depois da curva

        def obs(t):
            folgas_k.append(corpo_k.distancia(rk.x, rk.y, rk.rumo))
            f_ = mk.m.get("fase") if mk.m else None
            if not fases_k or fases_k[-1] != f_:
                fases_k.append(f_)
                if f_ == "reto" and "curva" in fases_k and not rumo_vao:
                    rumo_vao.append(rk.rumo)
            if f_ == "curva":
                cmds.append((rk.esq, rk.dir))
            if (mk.m and "curva" not in fases_k and 4.2 <= rk.x <= 6.0 and 3.0 <= rk.y <= 4.0
                    and abs(rk.v) < 0.01 and abs(rk.w) < 0.05):
                parado_zona[0] += 0.02
        ir(mk, destino)
        rodar(mk, rk, ck, 200, obs)
        check(f"Curva, {nome}: chega, passando pela curva, sem parar na zona da porta antes dela e com o corpo ≥ 5 cm",
              mk.resultado and mk.resultado["ok"] and "curva" in fases_k and parado_zona[0] == 0.0
              and min(folgas_k) >= CORPO_FOLGA_M,
              f"{mk.resultado and mk.resultado['texto']} · fases {fases_k} · parado na zona "
              f"{parado_zona[0]:.1f} s · corpo a {min(folgas_k) * 100:.1f} cm")
        if destino == "fora":
            # 11/11 (porta real, 10:29): a curva acaba torta e, corrigindo
            # andando, a reta passava do eixo 13° → batente. Agora para e acerta.
            i_c = fases_k.index("curva")
            check("Curva, ida: depois dela, antes do vão, PARA e acerta o rumo (entra a ≤ 4° do eixo)",
                  fases_k[i_c + 1:i_c + 2] == ["assentando"] and rumo_vao
                  and abs(normaliza_graus(rumo_vao[0] - 0.0)) <= S.MISSAO_PORTA_ALINHA_DEG,
                  f"fases {fases_k} · rumo ao entrar {rumo_vao and round(rumo_vao[0], 1)}°")
        check(f"Curva, {nome}: a roda de dentro anda (≥ 8%), freia (0) ou dá ré a 8% — nunca entre 0 e 8%",
              cmds and all(v == 0.0 or abs(v) >= 8.0 for e_, d_ in cmds for v in (e_, d_))
              and any(min(e_, d_) == 0.0 for e_, d_ in cmds),
              f"{len(cmds)} comandos, {sum(1 for e_, d_ in cmds if min(e_, d_) == 0) / max(len(cmds), 1) * 100:.0f}% com uma roda parada")
    # A RODA DE DENTRO ARRASTADA (bancada da curva, 29/10 14h): solta, o chão
    # a levava a 55–76% da de fora e o robô girou 7–25° dos 71°. Com a meta de
    # pulsos (freio + ré curta), a curva tem de fechar sem sair do arco —
    # inclusive se o freio elétrico não segurar nada (freio = livre = 0,7).
    import logging as _lg
    for arr in ({"livre": 0.7, "freio": 0.5}, {"livre": 0.7, "freio": 0.7}):
        for destino, (x0, y0, r0) in (("fora", (4.4, 5.2, -90.0)), ("sala", (7.0, 3.5, 180.0))):
            mq, rq, cq, sq, nq, tq = montar_missao(x0=x0, y0=y0, rumo0=r0, pois=SALA,
                                                   parede_porta=True, portas=[PORTA], canto=True)
            rq.arrasto = arr
            fol_q, giro_q, res_q, solta_q = [], [], [0], [0]

            def obs_q(t):
                fol_q.append(corpo_k.distancia(rq.x, rq.y, rq.rumo))
                if mq.m and mq.m.get("fase") == "curva":
                    giro_q.append(rq.rumo)
                    solta_q[0] += 0 if getattr(rq, "segura", False) else 1
                    if min(rq.esq, rq.dir) < 0:
                        res_q[0] += 1
            _hq = _Captura()
            _lg.getLogger("slam.missao").addHandler(_hq)
            ir(mq, destino)
            rodar(mq, rq, cq, 200, obs_q)
            _lg.getLogger("slam.missao").removeHandler(_hq)
            girou = abs(normaliza_graus(giro_q[-1] - giro_q[0])) if giro_q else 0.0
            check(f"Curva com a roda de dentro arrastada (solta {arr['livre']}, freada {arr['freio']}), "
                  f"{destino}: fecha a curva sem sair do arco e chega, corpo ≥ 5 cm",
                  mq.resultado and mq.resultado["ok"] and girou >= 60.0
                  and not any("saiu da curva" in t_ for t_ in _hq.linhas) and min(fol_q) >= CORPO_FOLGA_M
                  and solta_q[0] <= 1,          # o 1º passo ainda vê o comando da reta
                  f"{mq.resultado and mq.resultado['texto']} · girou {girou:.0f}° na curva · "
                  f"{res_q[0]} passos de ré · {solta_q[0]} passos com a parada solta · corpo {min(fol_q) * 100:.1f} cm · "
                  + " | ".join(t_ for t_ in _hq.linhas if "curva" in t_)[:200])
    # com a rampinha na porta (sobe entrando na sala), também sem parar
    import logging as _lg
    mr2, rr2, cr2, sr2, nr2, tr2 = montar_missao(x0=7.0, y0=3.5, rumo0=180.0, pois=SALA,
                                                 parede_porta=True, portas=[PORTA], canto=True)
    rr2.degrau = {"x": (4.88, 4.91), "pct": 10.5, "rampa": (4.88, 5.74), "vmenos": 0.07, "vmais": 0.10}
    ir(mr2, "sala")
    rodar(mr2, rr2, cr2, 200)
    check("Curva, volta com a rampinha (ressalto de 10,5%): chega",
          mr2.resultado and mr2.resultado["ok"], mr2.resultado and mr2.resultado["texto"])
    # empurrado para fora da curva: para e replaneja
    me2, re2, ce2, se2, ne2, te2 = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                                 parede_porta=True, portas=[PORTA], canto=True)
    log_e = []

    def empurra(t):
        if me2.m and me2.m.get("fase") == "curva" and not log_e:
            re2.empurrao = (0.35, 0.0)          # para dentro da curva (à esquerda do robô)
            log_e.append(t)
        elif log_e and t - log_e[0] > 0.5:
            re2.empurrao = None
    import logging as _lg
    _h = _Captura()
    _lg.getLogger("slam.missao").addHandler(_h)
    ir(me2, "fora")
    rodar(me2, re2, ce2, 200, empurra)
    _lg.getLogger("slam.missao").removeHandler(_h)
    check("Curva: empurrado para longe do arco (> 12 cm), para e replaneja",
          any("saiu da curva" in t_ for t_ in _h.linhas), " | ".join(t_ for t_ in _h.linhas if "curva" in t_)[:300])
    # rodas girando no ar na curva: sem avanço do rumo → cancela
    ma2, ra2, ca2, sa2, na2, ta2 = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                                 parede_porta=True, portas=[PORTA], canto=True)

    def no_ar(t):
        if ma2.m and ma2.m.get("fase") == "curva":
            ra2.rodas_no_ar = True
    ir(ma2, "fora")
    rodar(ma2, ra2, ca2, 200, no_ar)
    check("Curva: rodas girando no ar (o rumo não avança) → cancela 'sem avanço (na curva)'",
          ma2.resultado and not ma2.resultado["ok"] and "na curva" in ma2.resultado["texto"],
          ma2.resultado and ma2.resultado["texto"])
    corpo_largura(_meia)

    # INCLINAÇÃO PELO BNO (29/10): o roll do quadro RVC (frente-trás da base)
    # é decodificado e vai para o traço — só medida, para ver a rampinha.
    from sensors.heading_lock import HeadingLock
    def _quadro(yaw, pitch, roll):
        corpo_ = bytes([7]) + b"".join(int(round(v * 100)).to_bytes(2, "little", signed=True)
                                       for v in (yaw, pitch, roll)) + bytes(9)
        return bytes([0xAA, 0xAA]) + corpo_ + bytes([sum(corpo_) & 0xFF])
    hl = HeadingLock(reset_fn=lambda: True, power_on_fn=lambda: True, power_cycle_fn=lambda: True)

    class _Serial:
        def __init__(self, q):
            self.q = q
        def read(self, n):
            hl._running = False
            d, self.q = self.q[:n], self.q[n:]
            return d
    import sensors.heading_lock as _hlm
    _mock, _hlm.MOCK_MODE = _hlm.MOCK_MODE, False      # o laço do hardware, uma volta
    hl._serial, hl._running = _Serial(_quadro(12.5, -0.4, 3.25)), True
    try:
        hl._read_loop()
    finally:
        _hlm.MOCK_MODE = _mock
    check("BNO: o quadro RVC dá o yaw e também o roll (inclinação frente-trás)",
          abs(hl.yaw_deg - 12.5) < 0.01 and hl.roll_deg is not None and abs(hl.roll_deg - 3.25) < 0.01,
          f"yaw {hl.yaw_deg} roll {hl.roll_deg}")
    _meia = corpo_largura(0.21)                  # canto desenhado para 42 (ver corpo_largura)
    mt, rt, ct, st, nt, tt = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                           parede_porta=True, portas=[PORTA], canto=True)
    mt.heading.roll_deg = 2.4
    ir(mt, "fora")
    rodar(mt, rt, ct, 200)
    corpo_largura(_meia)
    import glob as _gl
    # o traço é gravado numa thread no fim da missão: espera o arquivo parar
    # de crescer (13/11: na Pi quente, lido pela metade, o teste falhava)
    _tam = [-1]

    def _traco_pronto():
        a = _gl.glob(os.path.join(tt, "tracos", "traco_*.csv"))
        t_ = sum(os.path.getsize(x) for x in a)
        pronto = bool(a) and t_ > 0 and t_ == _tam[0]
        _tam[0] = t_
        time.sleep(0.2)
        return pronto
    esperar(_traco_pronto, 5.0)
    arqs = sorted(_gl.glob(os.path.join(tt, "tracos", "traco_*.csv")))
    linhas_t = open(arqs[-1], encoding="utf8").read().splitlines() if arqs else []
    check("Traço: a coluna roll_bno_graus sai em cada linha",
          len(linhas_t) > 3 and linhas_t[1].endswith(",roll_bno_graus") and linhas_t[5].endswith(",2.4"),
          linhas_t[1][-40:] if len(linhas_t) > 1 else arqs)
    # 11/11: giros e pivôs com a pose no começo e no fim (o centro escorrega?)
    fases_t = [l.split(",")[13] for l in linhas_t[2:] if l.count(",") >= 14]
    fim_t = [l for l in linhas_t if ",giro_fim," in l]
    check("Traço: cada giro grava a pose no começo e no fim (e quanto o centro andou)",
          "giro_ini" in fases_t and fim_t and "centro andou" in fim_t[0],
          f"{sorted(set(fases_t))} · {fim_t[:1]}")


class _Captura(logging.Handler):
    """Guarda as mensagens do log (para conferir o que a missão disse)."""
    def __init__(self):
        super().__init__()
        self.linhas = []

    def emit(self, r):
        self.linhas.append(r.getMessage())


def test_forca_fixa():
    """09/11/2026: o reto anda com FORÇA FIXA por robô (o piloto de velocidade
    oscilava 8↔11,5% no robô real), desce em rampa para a chegada, freia só
    chegando e na porta, e a força que sobe ao empacar volta na hora."""
    section("FORÇA FIXA NO RETO, FREIO NA CHEGADA (09/11)")
    LONGE = [{"nome": "longe", "x": 6.0, "y": 3.5, "rumo": None}]

    def missao_reta(ganho=1.0, tau_embalo=0.0, degrau=None):
        mis, robo, c, st, nav, tmp = montar_missao(x0=2.0, y0=3.5, rumo0=0.0, pois=LONGE)
        orig = robo._v
        robo._v = lambda p: orig(p) * ganho          # piso/rodízio mais solto
        robo.tau_embalo = tau_embalo
        if degrau:
            robo.degrau = degrau
        return mis, robo, c

    # 1) cruzeiro liso: a força média das rodas fica na do trecho
    mis, robo, c = missao_reta()
    cruz = []

    def ver(t):
        if mis.m and mis.m.get("fase") == "reto" and 3.0 < robo.x < 4.5:
            cruz.append((robo.esq + robo.dir) / 2)
    ir(mis, "longe")
    rodar(mis, robo, c, 60, ver)
    med = sum(cruz) / max(len(cruz), 1)
    var = max(cruz or [0]) - min(cruz or [0])
    check("Reto: no cruzeiro a força média fica na do trecho (sem vai e vem) e chega",
          mis.resultado["ok"] and abs(med - S.MISSAO_RETO_PCT) <= 0.3 and var <= 0.6,
          f"média {med:.2f}% (trecho {S.MISSAO_RETO_PCT:.0f}%), variação {var:.2f} · {mis.resultado['texto']}")

    # 1b) LARGADA SUAVE (10/11, pedido do Prof.: tranco derrama as bebidas):
    # do repouso a força começa em MISSAO_LARGADA_DE_PCT e sobe sem degrau
    # até a do trecho em MISSAO_LARGADA_S
    ml, rl, cl = missao_reta()
    larg = []

    def ver_l(t):
        if ml.m and ml.m.get("fase") == "reto" and not larg_fim[0]:
            if max(rl.esq, rl.dir) > 0:
                larg.append((t, max(rl.esq, rl.dir)))
            if ml.m.get("largada_t0") is None and len(larg) > 1:
                larg_fim[0] = t
    larg_fim = [None]
    ir(ml, "longe")
    rodar(ml, rl, cl, 60, ver_l)
    pulo = max((b[1] - a[1] for a, b in zip(larg, larg[1:])), default=99)
    dur = (larg_fim[0] or 0) - (larg[0][0] if larg else 0)
    check("Reto: a largada começa devagar e sobe sem degrau até a força do trecho",
          ml.resultado["ok"] and larg and larg[0][1] <= S.MISSAO_LARGADA_DE_PCT + 1.0
          and pulo <= 1.0 and abs(dur - S.MISSAO_LARGADA_S) <= 0.3,
          f"1ª força {larg[0][1] if larg else 0:.1f}%, maior passo {pulo:.2f}%, rampa {dur:.2f} s")

    # 2) pouco atrito: freia chegando, nunca no cruzeiro
    mf, rf, cf = missao_reta(ganho=1.3, tau_embalo=8.0)
    fim_f, freio_cruz, freadas_f = [], [0], [0]

    def ver_f(t):
        if mf.m and mf.m.get("fase") in ("reto", "freio") and 0 < (mf.m.get("falta") or 9) < 0.15:
            fim_f.append(rf.v)
        if mf.m and mf.m.get("freando") and (mf.m.get("falta") or 0) > S.MISSAO_APROX_M:
            freio_cruz[0] += 1
        if mf.m:
            freadas_f[0] = max(freadas_f[0], mf.m.get("freadas") or 0)
    ir(mf, "longe")
    rodar(mf, rf, cf, 60, ver_f)
    check("Reto com pouco atrito (embalo lento): freia e chega aos últimos 15 cm a ≤ aproximação + 4 cm/s",
          mf.resultado["ok"] and fim_f and max(fim_f) <= S.MISSAO_VEL_APROX_MS + 0.04,
          f"até {max(fim_f or [0]) * 100:.1f} cm/s · {mf.resultado['texto']}")
    # 09/11, 17:33: no cruzeiro freava 9–11× por trecho (engasgo visível)
    check("Reto: no cruzeiro nunca freia", freio_cruz[0] == 0, f"{freio_cruz[0]} passos freando")
    # 09/11, 19:01: freava 2–3× por chegada (o freio e a força que sobe brigando)
    check("Reto: na chegada freia no máximo uma vez", freadas_f[0] <= 1, f"{freadas_f[0]} freadas")

    # 3) empacou num degrau: sobe a força, passa, e ela volta NA HORA
    md, rd, cd = missao_reta(degrau={"x": (3.0, 3.03), "pct": 11.5})
    depois = []

    def ver_d(t):
        if md.m and md.m.get("fase") == "reto" and 3.25 < rd.x < 3.6:
            depois.append((rd.esq + rd.dir) / 2)
    ir(md, "longe")
    rodar(md, rd, cd, 60, ver_d)
    check("Reto: no degrau a força sobe, passa e, 20 cm depois, já voltou à do trecho",
          md.resultado["ok"] and depois and max(depois) <= S.MISSAO_RETO_PCT + 0.6,
          f"força depois até {max(depois or [0]):.1f}% (trecho {S.MISSAO_RETO_PCT:.0f}%) · {md.resultado['texto']}")

    # 3a) EMPACADO, AS DUAS RODAS EMPURRAM (10/11, porta P3, 12:17): motores
    # bem desiguais (a malha segura a esquerda) e um degrau que pede a força
    # em CADA roda. Antes: esquerda no piso, direita no teto, não subia.
    mq, rq, cq = missao_reta(degrau={"x": (3.0, 3.08), "pct": S.MISSAO_TETO_PCT - 0.5, "por_roda": True})
    rq.assimetria = 1.6
    dif = []

    def ver_q(t):
        if (mq.m and mq.m.get("fase") == "reto" and 2.9 < rq.x < 3.08 and rq.v < 0.02
                and mq.m.get("forca_extra") and (mq.m.get("forca_v") or 0) < S.MISSAO_RETO_SOLTO_MS):
            dif.append(abs(rq.esq - rq.dir))
    ir(mq, "longe")
    rodar(mq, rq, cq, 60, ver_q)
    check("Reto: empacado no degrau, as duas rodas levam a mesma força e ele passa",
          mq.resultado["ok"] and dif and max(dif) < 0.01,
          f"diferença até {max(dif or [9]):.2f}% em {len(dif)} passos · {mq.resultado['texto']}")

    # 3a2) A RODA PATINA (10/11, 14:25, rampinha da P3): travado, a roda mais
    # forte gira no lugar — pelas rodas ele "anda", a força não subia e
    # cancelava "rodas giram e o robô não anda". O empacado vem do Aurora.
    mp, rp, cp = missao_reta(degrau={"x": (3.0, 3.08), "pct": S.MISSAO_TETO_PCT - 0.5,
                                     "por_roda": True, "patina": True})
    rp.assimetria = 1.6
    iguais = []

    def ver_p(t):
        if mp.m and mp.m.get("fase") == "reto" and mp.m.get("empacado"):
            iguais.append(abs(rp.esq - rp.dir) < 0.01)
    ir(mp, "longe")
    rodar(mp, rp, cp, 60, ver_p)
    check("Reto: empacado com uma roda patinando (Aurora parado) → as duas iguais, sobe e passa",
          mp.resultado["ok"] and iguais and all(iguais),
          f"{sum(iguais)}/{len(iguais)} passos iguais · {mp.resultado['texto']}")

    # 3a3) RAMPINHA DA PORTA (10/11, 15:20): subindo devagar, a correção de
    # rumo deixava uma roda no piso de 8% — a rampa torcia o robô. Agora, perto
    # da linha da porta e devagar, as duas fortes e correção pequena.
    PORTA_R = {"nome": "Porta 1", "a": [5.1, 3.075], "b": [5.1, 3.925]}
    mr, rr, cr, *_ = montar_missao(x0=3.6, y0=3.5, rumo0=0.0, pois=[{"nome": "lado", "x": 7.0, "y": 3.5, "rumo": None}],
                                   parede_porta=True, portas=[PORTA_R])
    rr.degrau = {"x": (0, 0), "pct": 0, "rampa": (4.65, 5.0), "vmenos": 0.14}
    rr.assimetria = 1.15
    na_r, lat_r = [], []

    def ver_r(t):
        if mr.m and mr.m.get("fase") == "reto" and 4.65 < rr.x < 5.0 and rr.v < 0.08:
            na_r.append((min(rr.esq, rr.dir), bool(mr.m.get("rampa"))))
        if 4.6 < rr.x < 5.6:
            lat_r.append(abs(rr.y - 3.5))
    ir(mr, "lado")
    rodar(mr, rr, cr, 150, ver_r)
    check("Porta: rampinha subindo devagar → as duas rodas fortes (≥ teto − 3), no eixo, e chega",
          mr.resultado and mr.resultado["ok"] and na_r
          and len(na_r) - sum(r_ for _, r_ in na_r) <= 15          # liga em até 0,3 s
          and all(f >= S.MISSAO_TETO_PCT - 3.01 for f, r_ in na_r if r_)
          and max(lat_r or [9]) <= 0.05,
          f"ligado em {sum(r_ for _, r_ in na_r)}/{len(na_r)} passos devagar, roda mais fraca "
          f"≥ {min([f for f, r_ in na_r if r_] or [0]):.1f}% · "
          f"desvio {max(lat_r or [0]) * 100:.1f} cm · {mr.resultado and mr.resultado['texto']}")

    # 3b) empacou a 4 cm do ponto (09/11, 18:38, na base, a 3 cm): para ali, não cancela
    # (até 3 cm a regra "dist ≤ 3 cm" já parava)
    me, re_, ce = missao_reta(degrau={"x": (5.955, 6.10), "pct": 99.0})
    ir(me, "longe")
    rodar(me, re_, ce, 90)
    check("Reto: empacou a menos de 5 cm do ponto → para ali e chega (não cancela 'sem avanço')",
          me.resultado["ok"], f"{(6.0 - re_.x) * 100:.1f} cm antes · {me.resultado['texto']}")

    # 4) a curva da porta com o robô mais solto: depois dela a força não fica no teto
    PORTA = {"nome": "Porta 1", "a": [5.1, 3.075], "b": [5.1, 3.925]}
    SALA = [{"nome": "sala", "x": 4.4, "y": 5.2, "rumo": None},
            {"nome": "fora", "x": 7.0, "y": 3.5, "rumo": None}]
    _meia = corpo_largura(0.21)                  # canto desenhado para 42 (ver corpo_largura)
    mk, rk, ck, sk, nk, tk = montar_missao(x0=4.4, y0=5.2, rumo0=-90.0, pois=SALA,
                                           parede_porta=True, portas=[PORTA], canto=True)
    orig = rk._v
    rk._v = lambda p: orig(p) * 1.5
    viu_curva, depois_f = [False], []

    def obs(t):
        if mk.m and mk.m.get("fase") == "curva":
            viu_curva[0] = True
        elif viu_curva[0] and mk.m and mk.m.get("fase") == "reto" and 5.3 < rk.x < 6.2:
            depois_f.append(max(rk.esq, rk.dir))
    ir(mk, "fora")
    rodar(mk, rk, ck, 200, obs)
    check("Curva da porta, robô 50% mais solto: chega e, depois da curva, a força não fica no teto",
          mk.resultado and mk.resultado["ok"] and viu_curva[0]
          and depois_f and sum(depois_f) / len(depois_f) < S.MISSAO_TETO_PCT,
          f"força depois {sum(depois_f or [0]) / max(len(depois_f), 1):.1f}% · "
          f"{mk.resultado and mk.resultado['texto']}")
    corpo_largura(_meia)


def test_vigia_do_giro():
    section("18. MISSÃO — a vigia BNO × Aurora no giro, sem alarme falso (30/09)")
    from slam.missao import GIRAR

    def preparar():
        mis, robo, c, st, nav, tmp = montar_missao(
            pois=[{"nome": "frente", "x": 4.0, "y": 3.5, "rumo": None}])
        ir(mis, "frente")
        mis.tick(0.02)                                   # a missão começa
        m = mis.m
        p0 = Pose(robo.x, robo.y, 10.0, c())
        mis._marcar_fase(GIRAR, p0, 50.0)                # BNO 50°, Aurora 10°
        m["giro_modo"] = "continuo"
        return mis, robo, c, m

    def alimentar(mis, c, seq):
        """seq = [(bno, rumo_aurora)], um por ciclo de 20 ms."""
        for bno, rumo in seq:
            c.anda(0.02)
            v = mis._vigias(Pose(2.0, 3.5, rumo, c()), bno)
            if v:
                return v[0]
        return None

    # 1) Giro de 185° à esquerda (Aurora +, BNO −), o Aurora 0,3 s atrasado.
    mis, robo, c, m = preparar()
    seq = []
    for k in range(1, 186):
        seq.append((50.0 - k, 10.0 + max(0, k - 15)))
    for _ in range(15):
        seq.append((50.0 - 185, 10.0 + 185))
    r = alimentar(mis, c, [(normaliza_graus(b), normaliza_graus(a)) for b, a in seq])
    check("Giro de 185°: passar por ±180° NÃO vira 'sentidos opostos'", r is None, str(r))

    # 2) "Espera" logo depois do giro contínuo, robô ainda girando por inércia
    #    e o Aurora atrasado 15°: não é hora de comparar.
    mis, robo, c, m = preparar()
    m["giro_modo"] = "espera"
    seq = [(50.0 - k, 10.0 + max(0, k - 15)) for k in range(1, 60)]
    r = alimentar(mis, c, [(normaliza_graus(b), normaliza_graus(a)) for b, a in seq])
    check("Ainda girando por inércia (Aurora 15° atrás): NÃO compara, não acusa", r is None, str(r))
    #    Parou de verdade e o Aurora alcançou: compara, e bate.
    seq = [(50.0 - 59, 10.0 + 59)] * 50
    r = alimentar(mis, c, [(normaliza_graus(b), normaliza_graus(a)) for b, a in seq])
    check("...parado e o Aurora alcançou: compara e bate (sem alarme)", r is None, str(r))

    # 3) A vigia continua pegando o que deve: parado, discordando 15°.
    mis, robo, c, m = preparar()
    m["giro_modo"] = "espera"
    seq = [(50.0 - k, 10.0 + k) for k in range(1, 41)] + [(50.0 - 40, 10.0 + 55)] * 50
    r = alimentar(mis, c, [(normaliza_graus(b), normaliza_graus(a)) for b, a in seq])
    check("Parado e discordando 15° → cancela ('discordam')", r and "discordam" in r, str(r))

    # 4) ...e o sinal trocado de verdade (espiral): cancela girando.
    mis, robo, c, m = preparar()
    seq = [(50.0 - k, 10.0 - k) for k in range(1, 40)]
    r = alimentar(mis, c, [(normaliza_graus(b), normaliza_graus(a)) for b, a in seq])
    check("BNO e Aurora girando para lados opostos → cancela na hora", r and "opostos" in r, str(r))

    # 5) Giro de 180° de ponta a ponta no robô de mentira com a inércia da
    #    sala (antes: "discordam (+165° × +155°)").
    mis, robo, c, st, nav, tmp = montar_missao(
        x0=5.0, y0=3.5, rumo0=0.0, pois=[{"nome": "atras", "x": 3.0, "y": 3.5, "rumo": None}])
    robo.tau_giro = 1.0
    ir(mis, "atras")
    rodar(mis, robo, c, 90)
    check("Meia-volta com inércia: chega, sem alarme falso",
          mis.resultado["ok"], mis.resultado["texto"])

    # 6) Robô que só começa a girar depois de a força subir: não é "travado".
    mis, robo, c, st, nav, tmp = montar_missao(
        pois=[{"nome": "lado", "x": 2.0, "y": 5.3, "rumo": None}])
    robo.giro_min_pct = 11.5              # só gira a partir de ~12%
    ir(mis, "lado")
    rodar(mis, robo, c, 90)
    check("Começo pesado (gira só perto de 12%): não cancela 'sem avanço' enquanto a força sobe",
          mis.resultado["ok"], mis.resultado["texto"])

    # 7) P5 (26/10): o contínuo a 12% fica preso; os pulsos tiram o robô de lá.
    mis, robo, c, st, nav, tmp = montar_missao(
        pois=[{"nome": "lado", "x": 2.0, "y": 5.3, "rumo": None}])
    robo.giro_preso_s = 6.0
    ir(mis, "lado")
    rodar(mis, robo, c, 120)
    d = math.hypot(robo.x - 2.0, robo.y - 5.3)
    check("Contínuo preso na força máxima → segue em pulsos (não cancela) e chega",
          mis.resultado["ok"] and d < 0.15 and robo.maior <= S.MISSAO_TETO_PCT + 1e-9,
          f"{d * 100:.0f} cm — {mis.resultado['texto']}")
    # ...e preso de verdade (nem 12% gira): os pulsos desistem pelo limite deles.
    mis, robo, c, st, nav, tmp = montar_missao(
        pois=[{"nome": "lado", "x": 2.0, "y": 5.3, "rumo": None}])
    robo.giro_min_pct = 13.0
    ir(mis, "lado")
    rodar(mis, robo, c, 180)
    check("Preso de verdade num giro grande → cancela pelos pulsos, dizendo a força",
          not mis.resultado["ok"] and "força até 12%" in mis.resultado["texto"],
          mis.resultado["texto"])


def test_braco():
    section("14. O braço do Aurora — a pose é do CENTRO de giro (30/09/2026)")
    from sensors.pose_source import centro_do_robo, fita_do_centro
    B = S.AURORA_BRACO_M
    check("Braço medido no settings (11/11): 10,0 cm atrás e 3,9 cm à esquerda",
          B == (-0.100, 0.039), f"{B}")

    def sensor_de(cx, cy, rumo):
        """Onde o Aurora de verdade diria que está, com o centro em (cx, cy)."""
        a = math.radians(rumo)
        f, l = B
        return cx + f * math.cos(a) - l * math.sin(a), cy + f * math.sin(a) + l * math.cos(a)

    com, sem = [], []
    for g in range(0, 360, 10):
        sx, sy = sensor_de(1.0, 2.0, g)
        x, y = centro_do_robo(sx, sy, g, B)
        com.append(math.hypot(x - 1.0, y - 2.0))
        sem.append(math.hypot(sx - 1.0, sy - 2.0))
    check("Girando no lugar, o centro convertido NÃO anda (< 1 mm)",
          max(com) < 0.001, f"máx {max(com) * 1000:.2f} mm")
    check("Sem a conversão, o 'centro' anda ~10,7 cm num giro (o tamanho do braço)",
          0.10 < max(sem) < 0.115, f"{max(sem) * 100:.1f} cm")

    fc = fita_do_centro(S.AURORA_FITA, B)
    check("Fita convertida: mesmo rumo, deslocada exatamente |braço|",
          fc[2] == FR and abs(math.hypot(fc[0] - FX, fc[1] - FY) - math.hypot(*B)) < 1e-9,
          f"({fc[0]:.4f}, {fc[1]:.4f}, {fc[2]})")

    # De ponta a ponta: AuroraPose com o Aurora de mentira reportando o PONTO
    # DO SENSOR, como o de verdade. A partida confere com a fita do centro.
    tmp = tempfile.mkdtemp(prefix="fase4_braco_")
    mapa = os.path.join(tmp, "mapa.stcm")
    with open(mapa, "wb") as f:
        f.write(b"mapa de mentira")
    sha = sha256_arquivo(mapa)
    m = Mundo()
    sx, sy = sensor_de(fc[0], fc[1], FR)
    m.reloc_pose = (sx, sy, FR)                 # robô exatamente na fita
    a = fonte(m, mapa, sha, fita=fc, braco_m=B)
    a.start()
    try:
        esperar(lambda: a.health()["conectado"])
        time.sleep(0.2)
        a.pedir_partida(lambda: True)
        h = a.health() if fim_da_partida(a) else {}
        check("Partida na fita com o braço → VERDE e a pose sai no CENTRO",
              str(a.partida["resultado"]).startswith("ok")
              and esperar(lambda: a.health()["valida"])
              and abs(a.health()["x_cm"] - fc[0] * 100) < 0.5
              and abs(a.health()["y_cm"] - fc[1] * 100) < 0.5,
              f"{a.partida['resultado']} · x={a.health()['x_cm']} y={a.health()['y_cm']}")

        desvios = []
        for g in range(5, 365, 5):                 # uma volta, 5° por leitura
            rumo = FR + g
            px, py = sensor_de(fc[0], fc[1], rumo)
            with m.lock:
                m.x, m.y, m.rumo = px, py, rumo
            esperar(lambda: abs(normaliza_graus(a.health()["rumo_deg"] - rumo)) < 0.2, 1.0)
            p = a.pose_valida()
            if p is None:
                desvios.append(None)
                continue
            desvios.append(math.hypot(p.x_m - fc[0], p.y_m - fc[1]))
        ok = all(d is not None for d in desvios)
        check("Uma volta no lugar: a pose do centro fica parada (< 1 cm) e sempre válida",
              ok and max(desvios) < 0.01,
              f"máx {max(d for d in desvios if d is not None) * 100:.2f} cm, "
              f"{sum(d is None for d in desvios)} inválidas")
    finally:
        a.stop()


# ─────────────────────────────────────────────
# 19. AMBIENTES (pacote de ambiente, Etapa A — decidido em 02/10/2026)
# docs/PRD.md §0 e §7; página https://claude.ai/artifact/3cqZvZGfP4wXKzLiudAaUJ
# ─────────────────────────────────────────────
def _pacote(raiz, pid, *, nome=None, mapa=b"MAPA-A", sha_ficha=None, planta=True,
            sha_planta=None, fita=(1.0, 2.0, 90.0), arquivado=False, desenho=True):
    """Escreve um pacote de ambiente de mentira em raiz/pid."""
    import hashlib
    p = os.path.join(raiz, pid)
    os.makedirs(os.path.join(p, "nav"), exist_ok=True)
    sha = hashlib.sha256(mapa).hexdigest() if mapa is not None else "f" * 64
    if mapa is not None:
        with open(os.path.join(p, "mapa.stcm"), "wb") as f:
            f.write(mapa)
    if planta:
        with open(os.path.join(p, "planta.json"), "w", encoding="utf-8") as f:
            json.dump({"mapa_sha256": sha_planta or sha, "res": 0.05, "min_x": -5.0,
                       "max_y": 5.0, "largura_px": 200, "altura_px": 200,
                       "eixo_paredes_deg": 0.0, "paredes": []}, f)
    if desenho:                       # B5: o desenho já foi salvo uma vez
        with open(os.path.join(p, "nav", "nav.json"), "w", encoding="utf-8") as f:
            json.dump({"versao": 1, "quando": "2026-10-02 10:00:00", "quem": "harness",
                       "mapa_sha256": sha, "areas": [], "pois": []}, f)
    with open(os.path.join(p, "ficha.json"), "w", encoding="utf-8") as f:
        json.dump({"id": pid, "nome": nome or pid, "criado": "2026-10-02 10:00:00",
                   "quem": "harness", "mapa_sha256": sha_ficha or sha,
                   "fita": list(fita) if fita else None, "arquivado": arquivado}, f)
    return sha


def test_ambientes():
    section("19. AMBIENTES — escolher e trocar o pacote de ambiente (Etapa A, 02/10)")
    try:
        from slam.ambientes import Ambientes, resolver, migrar
    except ImportError as e:
        check("slam/ambientes.py existe", False, str(e))
        return
    raiz = os.path.join(tempfile.mkdtemp(prefix="fase4_amb_"), "ambientes")
    amb = Ambientes(raiz)
    check("Sem a pasta de ambientes: existe() = False e nenhum ativo",
          not amb.existe() and amb.ativo() is None)

    sha_sala = _pacote(raiz, "sala", nome="Sala do lab", mapa=b"SALA")
    _pacote(raiz, "corredor", mapa=b"CORREDOR", fita=None)
    _pacote(raiz, "semplanta", mapa=b"SP", planta=False)
    _pacote(raiz, "plantaerrada", mapa=b"PE", sha_planta="b" * 64)
    _pacote(raiz, "trocado", mapa=b"OUTRO", sha_ficha="c" * 64)
    _pacote(raiz, "semmapa", mapa=None)
    _pacote(raiz, "velho", mapa=b"VELHO", arquivado=True)
    os.makedirs(os.path.join(raiz, "lixo"), exist_ok=True)   # pasta sem ficha

    def est(pid):
        return amb.avaliar(pid)
    check("Pacote completo (sha, planta do mesmo sha, fita) → PRONTO",
          est("sala")["estado"] == "pronto" and est("sala")["motivos"] == [], str(est("sala")))
    e = est("corredor")
    check("Sem fita medida → RASCUNHO, dizendo 'fita'",
          e["estado"] == "rascunho" and any("fita" in m for m in e["motivos"]), str(e))
    e = est("semplanta")
    check("Sem planta → RASCUNHO, dizendo 'planta'",
          e["estado"] == "rascunho" and any("planta" in m for m in e["motivos"]), str(e))
    e = est("plantaerrada")
    check("Planta de outro mapa (sha) → RASCUNHO",
          e["estado"] == "rascunho" and any("planta" in m for m in e["motivos"]), str(e))
    e = est("trocado")
    check("Mapa que não confere com a ficha (sha) → INVÁLIDO",
          e["estado"] == "invalido" and any("sha" in m for m in e["motivos"]), str(e))
    check("Mapa ausente → INVÁLIDO", est("semmapa")["estado"] == "invalido")
    check("Pasta sem ficha → INVÁLIDO, sem exceção", est("lixo")["estado"] == "invalido")
    check("Pacote arquivado aparece como arquivado", est("velho")["arquivado"] is True)
    check("Nome com '..' ou barra é recusado (não sai da pasta)",
          est("../fora")["estado"] == "invalido" and est("a/b")["estado"] == "invalido")

    contas = {"n": 0}

    def sha_contado(c):
        contas["n"] += 1
        return sha256_arquivo(c)
    amb2 = Ambientes(raiz, sha_fn=sha_contado)
    amb2.listar(); n1 = contas["n"]; amb2.listar()
    check("O sha de cada mapa é calculado uma vez (o .stcm tem até 60 MB)",
          n1 > 0 and contas["n"] == n1, f"{n1} → {contas['n']}")

    # ─── o ambiente ativo ───
    check("Pasta existe mas sem ativo.json → nenhum ativo", amb.ativo() is None)
    livre = dict(missao_ativa=False, editando=False, andando=False)
    ok, msg = amb.pedir_troca("sala", "operador", **livre)
    a = amb.ativo()
    check("Trocar para um pacote pronto → aceito e ativo.json aponta para ele",
          ok and a and a["id"] == "sala" and a["estado"] == "pronto", msg)
    with open(os.path.join(raiz, "ativo.json"), encoding="utf-8") as f:
        reg = json.load(f)
    check("ativo.json guarda quem e quando", reg.get("quem") == "operador" and reg.get("quando"))
    check("ativo() traz os caminhos do pacote (mapa, sha, fita, planta, áreas)",
          a["mapa"].endswith(os.path.join("sala", "mapa.stcm")) and a["mapa_sha256"] == sha_sala
          and tuple(a["fita"]) == (1.0, 2.0, 90.0)
          and a["planta_json"].endswith(os.path.join("sala", "planta.json"))
          and a["nav_dir"].endswith(os.path.join("sala", "nav")), str(a))
    lst = amb.listar()
    check("listar() traz todos os pacotes e marca o ativo",
          len(lst) == 8 and [p["id"] for p in lst if p["ativo"]] == ["sala"])

    antes = open(os.path.join(raiz, "ativo.json"), "rb").read()
    casos = [
        ("missão em curso", dict(livre, missao_ativa=True), "corredor", "missão"),
        ("editor de áreas aberto", dict(livre, editando=True), "corredor", "edi"),
        ("robô andando", dict(livre, andando=True), "corredor", "parado"),
        ("modo mapeamento", dict(livre, mapeando=True), "corredor", "mapeamento"),
        ("pacote inválido", livre, "trocado", "inválido"),
        ("pacote arquivado", livre, "velho", "arquivado"),
        ("pacote que não existe", livre, "nada", "não existe"),
        ("o mesmo que já está ativo", livre, "sala", "já"),
    ]
    for nome, kw, alvo, palavra in casos:
        ok, msg = amb.pedir_troca(alvo, "operador", **kw)
        check(f"Troca recusada: {nome} (diz o motivo)",
              not ok and palavra in msg.lower(), msg)
    check("Nenhuma troca recusada mexeu no ativo.json",
          open(os.path.join(raiz, "ativo.json"), "rb").read() == antes)
    ok, msg = amb.pedir_troca("corredor", "operador", **livre)
    check("Trocar para um RASCUNHO é permitido (para desenhar e medir a fita)",
          ok and amb.ativo()["id"] == "corredor", msg)

    with open(os.path.join(raiz, "ativo.json"), "w", encoding="utf-8") as f:
        f.write("{estragado")
    check("ativo.json estragado → nenhum ativo, sem exceção", amb.ativo() is None)
    with open(os.path.join(raiz, "ativo.json"), "w", encoding="utf-8") as f:
        json.dump({"id": "sumiu"}, f)
    check("ativo.json apontando para pacote que sumiu → nenhum ativo", amb.ativo() is None)
    amb.pedir_troca("sala", "operador", **livre)

    ok, msg = amb.arquivar("sala", "operador")
    check("Arquivar o pacote ATIVO → recusado", not ok and "ativo" in msg.lower(), msg)
    ok, msg = amb.arquivar("semplanta", "operador")
    check("Arquivar outro pacote → aceito, e ele continua no disco",
          ok and est("semplanta")["arquivado"]
          and os.path.isfile(os.path.join(raiz, "semplanta", "mapa.stcm")), msg)
    check("Não existe 'apagar' no painel (decisão 6)", not hasattr(amb, "apagar"))

    # ─── o que o serviço usa: resolver() ───
    LEG = {"mapa": "/legado/m.stcm", "mapa_sha256": "d" * 64, "fita": (0.1, 0.2, 30.0),
           "planta_json": "/legado/m_planta.json", "nav_dir": "/legado/nav"}
    r = resolver(Ambientes(os.path.join(raiz, "nao_existe")), LEG)
    check("Sem pasta de ambientes (antes da migração) → configuração antiga, missão permitida",
          r["mapa"] == LEG["mapa"] and r["missao_motivo"] is None
          and r["ambiente"]["estado"] == "legado")
    r = resolver(amb, LEG)
    check("Ambiente PRONTO ativo → caminhos do pacote, missão permitida",
          r["mapa_sha256"] == sha_sala and r["missao_motivo"] is None
          and r["ambiente"]["id"] == "sala" and r["ambiente"]["nome"] == "Sala do lab")
    amb.pedir_troca("corredor", "operador", **livre)
    r = resolver(amb, LEG)
    check("Ambiente RASCUNHO ativo → missão indisponível, dizendo por quê",
          bool(r["missao_motivo"]) and "rascunho" in r["missao_motivo"] and r["fita"] is None,
          str(r["missao_motivo"]))
    os.remove(os.path.join(raiz, "ativo.json"))
    r = resolver(amb, LEG)
    check("Pasta existe mas nenhum ativo → missão indisponível, sem mapa (não cai no legado)",
          r["mapa"] is None and bool(r["missao_motivo"]) and r["ambiente"]["estado"] == "nenhum")

    # ─── as peças aceitam um ambiente sem fita ───
    v = PoseValidator(fita=None, fita_tol_m=0.15, fita_tol_deg=5.0, max_idade_s=0.5,
                      salto_m=0.25, salto_deg=15.0, estavel_s=1.0, aquecimento_s=1.0)
    ok, msg = v.on_localizou(Pose(0.0, 0.0, 0.0, time.monotonic()))
    check("Validador sem fita: nunca aceita a localização ('fita não medida')",
          not ok and "fita" in msg, msg)
    from sensors.pose_source import fita_do_centro
    check("fita_do_centro(None) → None", fita_do_centro(None, (-0.05, 0.07)) is None)
    ap = AuroraPose(ip="0.0.0.0", mapa=None, mapa_sha256=None, validator=v)
    ap._conectado = True
    ok, msg = ap.pedir_partida(lambda: True)
    check("'Localizar na fita' recusado sem mapa válido / sem fita",
          not ok and ("fita" in msg or "ambiente" in msg), msg)

    mis, _r, _c, _st, nav_m, _t = montar_missao(pois=[{"nome": "mesa9", "x": 3.0, "y": 3.5}])
    mis.indisponivel = "ambiente Corredor é rascunho: fita não medida"
    ok, msg = mis.iniciar("base", "operador", None)
    check("Missão indisponível no rascunho: recusa com o motivo do ambiente",
          not ok and "rascunho" in msg, msg)
    # Achado na bancada de 02/10 (12:16): no Corredor, "ver rota" de um POI
    # salvo dizia "POI não encontrado no desenho salvo" em vez do motivo.
    from core.motor_driver import MotorDriver
    from web.server import create_app
    cr = create_app(motors=MotorDriver(), state={"robot_id": 1}, nav=nav_m,
                    missao=mis).test_client()
    cr.post("/login", data={"usuario": "operador", "senha": _SENHA})
    r = cr.get("/api/nav/rota?poi=mesa9")
    j = r.get_json() or {}
    check("Ver rota no rascunho: diz o motivo do ambiente, não 'POI não encontrado'",
          r.status_code == 409 and "rascunho" in j.get("motivo", ""), f"{r.status_code} {j}")

    # ─── áreas e POIs são de cada pacote ───
    from slam.mapa_nav import NavStore
    _pacote(raiz, "sala2", mapa=b"SALA2")
    s1 = amb.avaliar("sala"); s2 = amb.avaliar("sala2")
    n1 = NavStore(os.path.join(raiz, "sala", "nav"), s1["mapa_sha256"], 0.5,
                  planta_json=os.path.join(raiz, "sala", "planta.json"))
    ok, _ = n1.salvar({"mapa_sha256": s1["mapa_sha256"], "areas": [],
                       "pois": [{"nome": "mesa1", "x": 0.0, "y": 0.0}]}, "operador",
                      n1.carregar()["versao"])
    n2 = NavStore(os.path.join(raiz, "sala2", "nav"), s2["mapa_sha256"], 0.5,
                  planta_json=os.path.join(raiz, "sala2", "planta.json"))
    check("POIs salvos num ambiente não aparecem no outro",
          ok and n1.poi("mesa1") and n2.poi("mesa1") is None)

    # ─── dashboard ───
    from core.motor_driver import MotorDriver
    from web.server import create_app
    amb.pedir_troca("sala", "operador", **livre)
    reinicios = []

    class _Mis:
        ativa = False

    class _Nav:
        def editando(self):
            return False
    mis_web = _Mis()
    app = create_app(motors=MotorDriver(), state={"robot_id": 1}, nav=_Nav(), missao=mis_web,
                     parado_fn=lambda: True, ambientes=amb,
                     reiniciar_fn=lambda: reinicios.append(1))
    cl = app.test_client()
    check("GET /ambientes sem login → vai para o login",
          cl.get("/ambientes").status_code in (301, 302))
    check("GET /api/ambientes sem login → 401", cl.get("/api/ambientes").status_code == 401)
    r = cl.post("/api/ambientes/usar", json={"id": "corredor"})
    check("POST /api/ambientes/usar sem login → 401, nada muda, não reinicia",
          r.status_code == 401 and amb.ativo()["id"] == "sala" and not reinicios)
    cl.post("/login", data={"usuario": "operador", "senha": _SENHA})
    check("GET /ambientes com login → 200", cl.get("/ambientes").status_code == 200)
    d = cl.get("/api/ambientes").get_json()
    check("/api/ambientes lista os pacotes com estado e o ativo (sem caminhos do disco)",
          d["ok"] and d["ativo"] == "sala"
          and {p["id"]: p["estado"] for p in d["pacotes"]}.get("corredor") == "rascunho"
          and all("mapa" not in p for p in d["pacotes"]))
    mis_web.ativa = True
    r = cl.post("/api/ambientes/usar", json={"id": "corredor"})
    check("Com missão em curso → 409 e não reinicia",
          r.status_code == 409 and not reinicios and amb.ativo()["id"] == "sala")
    mis_web.ativa = False
    r = cl.post("/api/ambientes/usar", json={"id": "corredor"})
    check("Troca aceita → 200, ativo.json muda e o serviço é reiniciado (decisão 7)",
          r.status_code == 200 and amb.ativo()["id"] == "corredor" and reinicios == [1])
    r = cl.post("/api/ambientes/arquivar", json={"id": "plantaerrada"})
    check("Arquivar pelo painel → 200", r.status_code == 200 and est("plantaerrada")["arquivado"])
    st = create_app(motors=MotorDriver(), state={
        "robot_id": 1, "ambiente": {"id": "sala", "nome": "Sala", "estado": "pronto"}}
    ).test_client()
    st.post("/login", data={"usuario": "operador", "senha": _SENHA})
    check("/api/status leva o ambiente ativo",
          (st.get("/api/status").get_json().get("ambiente") or {}).get("id") == "sala")

    # ─── a migração (uma vez, na Pi) ───
    import hashlib
    base = tempfile.mkdtemp(prefix="fase4_mig_")
    os.makedirs(os.path.join(base, "mapas"))
    leg_mapa = os.path.join(base, "mapas", "lab.stcm")
    with open(leg_mapa, "wb") as f:
        f.write(b"LAB")
    sha_lab = hashlib.sha256(b"LAB").hexdigest()
    with open(os.path.join(base, "mapas", "lab_planta.json"), "w", encoding="utf-8") as f:
        json.dump({"mapa_sha256": sha_lab, "res": 0.05, "min_x": -5, "max_y": 5,
                   "largura_px": 200, "altura_px": 200}, f)
    with open(os.path.join(base, "mapas", "lab_planta.png"), "wb") as f:
        f.write(b"PNG")
    leg_nav = os.path.join(base, "navegacao")
    os.makedirs(os.path.join(leg_nav, "historico"))
    with open(os.path.join(leg_nav, "nav.json"), "w", encoding="utf-8") as f:
        json.dump({"versao": 7, "mapa_sha256": sha_lab, "areas": [], "pois": []}, f)
    with open(os.path.join(leg_nav, "historico", "nav_v0006.json"), "w") as f:
        f.write("{}")
    with open(os.path.join(leg_nav, "missoes.jsonl"), "w") as f:     # é do robô
        f.write("{}")
    os.makedirs(os.path.join(leg_nav, "tracos"))
    cor_mapa = os.path.join(base, "mapas", "cor.stcm")
    with open(cor_mapa, "wb") as f:
        f.write(b"COR")
    legado = {"id": "sala_lab", "nome": "Sala do lab", "mapa": leg_mapa,
              "mapa_sha256": sha_lab,
              "planta_json": os.path.join(base, "mapas", "lab_planta.json"),
              "nav_dir": leg_nav, "fita": (-0.343, 0.1277, 126.8)}
    extras = [{"id": "corredor", "nome": "Corredor", "mapa": cor_mapa,
               "mapa_sha256": hashlib.sha256(b"COR").hexdigest(), "planta_json": None,
               "nav_dir": None, "fita": None}]
    raiz_m = os.path.join(base, "ambientes")
    mtime = os.path.getmtime(leg_mapa)
    migrar(raiz_m, legado, extras)
    am = Ambientes(raiz_m)
    check("Migração: a sala vira pacote PRONTO e fica ativa",
          am.avaliar("sala_lab")["estado"] == "pronto" and (am.ativo() or {}).get("id") == "sala_lab")
    nv = json.load(open(os.path.join(raiz_m, "sala_lab", "nav", "nav.json"), encoding="utf-8"))
    check("Migração: áreas/POIs (versão 7) e histórico vêm junto",
          nv["versao"] == 7 and os.path.isfile(
              os.path.join(raiz_m, "sala_lab", "nav", "historico", "nav_v0006.json")))
    check("Migração: o registro de missões e os traços NÃO vão (são do robô)",
          not os.path.exists(os.path.join(raiz_m, "sala_lab", "nav", "missoes.jsonl"))
          and not os.path.exists(os.path.join(raiz_m, "sala_lab", "nav", "tracos")))
    check("Migração: a planta vai junto (png também)",
          os.path.isfile(os.path.join(raiz_m, "sala_lab", "planta.png")))
    check("Migração: o corredor vira RASCUNHO (sem fita, sem planta)",
          am.avaliar("corredor")["estado"] == "rascunho")
    check("Migração COPIA: os arquivos antigos ficam onde estavam",
          os.path.isfile(leg_mapa) and os.path.getmtime(leg_mapa) == mtime
          and os.path.isfile(os.path.join(leg_nav, "nav.json")))
    ficha1 = open(os.path.join(raiz_m, "sala_lab", "ficha.json"), "rb").read()
    am.pedir_troca("corredor", "operador", **livre)
    migrar(raiz_m, legado, extras)
    check("Rodar a migração de novo não muda nada (nem o ativo)",
          open(os.path.join(raiz_m, "sala_lab", "ficha.json"), "rb").read() == ficha1
          and Ambientes(raiz_m).ativo()["id"] == "corredor")
    try:
        migrar(raiz_m, dict(legado, mapa_sha256="e" * 64, id="outra"), [])
        check("Migração recusa mapa cujo sha não confere", False)
    except ValueError:
        check("Migração recusa mapa cujo sha não confere", True)

    # ─── fiação e Regra Nº 0 ───
    src_amb = open(os.path.join(_ROOT, "slam", "ambientes.py"), encoding="utf-8").read()
    check("slam/ambientes.py não move o robô (sem set_speed/GPIO)",
          "set_speed" not in src_amb and "GPIO" not in src_amb)
    src_main = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("main.py monta mapa, fita, planta e áreas a partir do ambiente ativo",
          "resolver(" in src_main and "ambientes=" in src_main and "reiniciar_fn=" in src_main)
    corpo_tel = src_main.split("def _fleet_telemetry_loop")[1].split("\ndef ")[0]
    check("A telemetria da frota leva o ambiente (a Torre mostra)", '"ambiente"' in corpo_tel)
    src_pl = open(os.path.join(_HERE, "aurora_planta.py"), encoding="utf-8").read()
    check("aurora_planta.py grava dentro do pacote (--pacote), nunca ao lado do mapa antigo",
          "--pacote" in src_pl and "AURORA_MAPA" not in src_pl)


# ─────────────────────────────────────────────
# 20. MAPEAR PELO PAINEL (pacote de ambiente, Etapa B.1 — 02/10/2026)
# Plano: https://claude.ai/artifact/8mDpKzRHV1WqzmXmnJATYj
# ─────────────────────────────────────────────
def test_mapeamento():
    section("20. MAPEAR PELO PAINEL — os passos e o Aurora (Etapa B.1, 02/10)")
    try:
        from slam.mapeamento import Mapeamento
        from slam.ambientes import Ambientes
    except ImportError as e:
        check("slam/mapeamento.py existe", False, str(e))
        return
    import hashlib
    from sensors.pose_source import fita_do_centro

    raiz = os.path.join(tempfile.mkdtemp(prefix="fase4_map_"), "ambientes")
    sha_sala = _pacote(raiz, "sala", nome="Sala", mapa=b"SALA", fita=(FX, FY, FR))
    amb = Ambientes(raiz)
    livre = dict(missao_ativa=False, editando=False, andando=False)
    amb.pedir_troca("sala", "operador", **livre)
    vd = os.path.join(os.path.dirname(raiz), "varreduras")

    BR = (-0.053, 0.072)
    m = Mundo()
    m.reloc_pose = (1.20, -0.40, 35.0)          # onde a fita do lugar novo fica no mapa novo
    m.mapa_novo = b"MAPA-NOVO-DO-CORREDOR"
    plantas = []

    def planta_fake(sdk, destino_base, mapa_sha, nome):
        plantas.append(destino_base)
        with open(destino_base + ".json", "w", encoding="utf-8") as f:
            json.dump({"mapa_sha256": mapa_sha, "res": 0.05, "min_x": -5, "max_y": 5,
                       "largura_px": 200, "altura_px": 200}, f)
        with open(destino_base + ".png", "wb") as f:
            f.write(b"PNG")
        return {"mapa_sha256": mapa_sha}
    a = fonte(m, os.path.join(raiz, "sala", "mapa.stcm"), sha_sala,
              fita=fita_do_centro((FX, FY, FR), BR), braco_m=BR)
    a.start()
    esperar(lambda: a._conectado)

    imp = {"msg": None}
    parado = {"v": True}
    disco = {"mb": 50_000}
    c = Relogio()
    def gerador_fake(pasta):               # o slam/mapa_c1 de mentira: planta + resumo
        sha_f = json.load(open(os.path.join(pasta, "ficha.json"), encoding="utf-8"))["mapa_sha256"]
        planta_fake(None, os.path.join(pasta, "planta"), sha_f, "x")
        return {"planta": True}
    mp = Mapeamento(raiz, a, impedimentos_fn=lambda: imp["msg"],
                    parado_fn=lambda: parado["v"], varreduras_dir=vd, clock=c,
                    livre_mb_fn=lambda: disco["mb"], fita_tol=(0.02, 1.0),
                    aviso_m=0.05, min_coletas=2, laser_coleta_s=1.0,
                    gerar_mapas_fn=gerador_fake)

    def ate(fases, limite=5.0):
        ok = esperar(lambda: (mp.tick() or True) and mp.estado()["fase"] in fases, limite)
        return ok

    # ─── antes de começar ───
    check("Sem mapeamento: nenhum passo anda (concluir passada 1 recusado)",
          not mp.concluir_mapa("operador")[0] and not mp.medir_fita("operador")[0]
          and not mp.iniciar_coleta("operador")[0] and not mp.concluir("operador")[0])
    check("Sem mapeamento: ativo = False", mp.ativo is False)

    for nome, prep, palavra in [
            ("missão em curso", lambda: imp.update(msg="há uma missão em curso"), "missão"),
            ("partida em andamento", lambda: imp.update(msg="a partida já está em andamento"), "partida"),
            ("robô andando", lambda: parado.update(v=False), "parado"),
            ("menos de 1 GB livre", lambda: disco.update(mb=500), "espaço")]:
        prep()
        ok, msg = mp.iniciar("Corredor 2", "operador")
        check(f"Começar recusado: {nome} (diz o motivo)", not ok and palavra in msg.lower(), msg)
        imp["msg"] = None; parado["v"] = True; disco["mb"] = 50_000
    ok, msg = mp.iniciar("", "operador")
    check("Começar sem nome → recusado", not ok, msg)
    ok, msg = mp.iniciar("Sala", "operador")
    check("Nome de um ambiente que já existe → recusado", not ok and "existe" in msg, msg)
    mp_sem = Mapeamento(raiz, None, impedimentos_fn=lambda: None, parado_fn=lambda: True,
                        varreduras_dir=vd, clock=c, livre_mb_fn=lambda: 50_000)
    ok, msg = mp_sem.iniciar("X", "operador")
    check("Robô sem Aurora → recusado", not ok and "aurora" in msg.lower(), msg)

    # ─── passada 1 ───
    ok, msg = mp.iniciar("Corredor 2", "operador")
    e = mp.estado()
    check("Começar: aceito, com id do nome + data", ok and e["id"].startswith("corredor_2_"), f"{msg} {e.get('id')}")
    pid = e["id"]
    check("A pasta parcial existe e NÃO aparece na lista de ambientes",
          os.path.isdir(os.path.join(raiz, pid + ".parcial")) and pid not in amb.ids())
    check("Zerou o Aurora para mapear → fase 'mapeando'",
          ate({"mapeando"}) and not m.mapa_carregado and a.modo_mapeamento, str(mp.estado()))
    check("Durante o mapeamento: mp.ativo = True", mp.ativo)
    ok, msg = a.pedir_partida(lambda: True)
    check("Durante o mapeamento: 'Localizar na fita' recusado (apagaria o mapa novo)",
          not ok and "mapeamento" in msg, msg)
    check("Ordem: medir a fita antes de salvar o mapa → recusado",
          not mp.medir_fita("operador")[0])
    check("Ordem: coletar antes de medir a fita → recusado",
          not mp.iniciar_coleta("operador")[0])
    ok, msg = mp.iniciar("Outro", "operador")
    check("Um mapeamento por vez", not ok, msg)

    parado["v"] = False
    ok, msg = mp.concluir_mapa("operador")
    check("Concluir passada 1 com o robô andando → recusado", not ok and "parado" in msg, msg)
    parado["v"] = True
    m.download_ok = False
    ok, msg = mp.concluir_mapa("operador")
    check("Download que falha: o passo volta para 'mapeando' e diz o erro",
          ok and ate({"mapeando"}) and "falh" in (mp.estado().get("erro") or ""),
          str(mp.estado()))
    m.download_ok = True
    ok, msg = mp.concluir_mapa("operador")
    check("Concluir passada 1 → 'mapa_salvo'", ok and ate({"mapa_salvo"}), str(mp.estado()))
    parcial = os.path.join(raiz, pid + ".parcial")
    sha_novo = hashlib.sha256(m.mapa_novo).hexdigest()
    check("O .stcm baixado foi gravado no pacote",
          open(os.path.join(parcial, "mapa.stcm"), "rb").read() == m.mapa_novo)
    # 02/10 17:00: gerar a planta pelo SDK DENTRO do serviço derrubou o
    # processo (SIGSEGV). Salvar agora é só o download; a planta vem da coleta.
    check("Salvar o mapa NÃO chama o SDK para a planta (SIGSEGV de 02/10)",
          not plantas and not os.path.exists(os.path.join(parcial, "planta.json")))

    # ─── medir a fita ───
    m.deriva = 0.01                                  # 1 cm por leitura: medidas discordam
    ok, msg = mp.medir_fita("operador")
    check("Medidas da fita que discordam → recusado, volta a 'mapa_salvo'",
          ok and ate({"mapa_salvo"}) and "discord" in (mp.estado().get("erro") or ""),
          str(mp.estado().get("erro")))
    m.deriva = 0.0
    ok, msg = mp.medir_fita("operador")
    check("Medir a fita → 'fita_medida'", ok and ate({"fita_medida"}), str(mp.estado()))
    ficha = json.load(open(os.path.join(parcial, "ficha.json"), encoding="utf-8"))
    f = ficha.get("fita") or [0, 0, 0]
    check("A fita gravada é o PONTO DO AURORA (convenção de sempre), não o centro",
          abs(f[0] - 1.20) < 0.002 and abs(f[1] + 0.40) < 0.002 and abs(f[2] - 35.0) < 0.2, str(f))
    check("Depois de medir, o robô está localizado no mapa novo (a coleta grava a pose)",
          a.pose_valida() is not None, a.motivo())
    check("A1 (23/10): mapear põe o Aurora no modo de MAPEAR; medir a fita, no SÓ "
          "LOCALIZAÇÃO (a coleta não acrescenta pontos ao mapa salvo)",
          "mapeamento" in m.modos and m.modos[-1] == "localizacao"
          and a.health()["modo_aurora"] == "localizacao", str(m.modos))

    # ─── coleta ───
    ok, msg = mp.concluir("operador")
    check("Concluir sem as 2 passadas de coleta → recusado", not ok and "2" in msg, msg)
    os.makedirs(vd, exist_ok=True)

    def grava(t, rotulo):
        ch = time.strftime("%Y-%m-%d/%H", time.localtime(t))
        p = os.path.join(vd, ch + ".jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": t, "rotulo": rotulo}) + "\n")
    grava(c() - 5, "antes")
    ok, _ = mp.iniciar_coleta("operador")
    check("Começar passada de coleta → 'coletando' e o laser do Aurora liga (1 s)",
          ok and mp.estado()["fase"] == "coletando" and a.laser_periodo_s == 1.0)
    c.anda(1); grava(c(), "p2"); c.anda(60); grava(c(), "p2"); c.anda(1)
    ok, _ = mp.terminar_coleta("operador")
    check("Terminar passada → laser desliga, 1 passada contada",
          ok and a.laser_periodo_s == 0 and len(mp.estado()["coletas"]) == 1)
    c.anda(10); grava(c(), "entre"); c.anda(1)
    mp.iniciar_coleta("operador"); c.anda(1); grava(c(), "p3"); c.anda(1)
    mp.terminar_coleta("operador")
    c.anda(5); grava(c(), "depois")

    # ─── concluir (com a pose escorregada 7 cm: B6 avisa, não bloqueia) ───
    with m.lock:
        m.x += 0.07
    ok, msg = mp.concluir("operador")
    check("Concluir → aceito", ok, msg)
    check("Concluir termina com o pacote criado", ate({None}, 8.0), str(mp.estado()))
    r = mp.estado().get("ultimo") or {}
    check("Conferência na fita: escorregou 7 cm → AVISO com o número (B6), sem bloquear",
          r.get("aviso") and "7" in r["aviso"] and r.get("ok"), str(r))
    check("O pacote novo aparece na lista e a pasta parcial sumiu",
          pid in amb.ids() and not os.path.exists(parcial))
    plf = json.load(open(os.path.join(raiz, pid, "planta.json"), encoding="utf-8"))
    check("A planta (feita no fim, pelo gerador) leva o sha do mapa BAIXADO",
          plf.get("mapa_sha256") == sha_novo)
    e = amb.avaliar(pid)
    check("Recém-mapeado fica RASCUNHO até alguém salvar o desenho (B5)",
          e["estado"] == "rascunho" and any("desenho" in t for t in e["motivos"]), str(e))
    linhas = []
    for n in sorted(os.listdir(os.path.join(raiz, pid, "coleta"))):
        linhas += [json.loads(x)["rotulo"] for x in open(os.path.join(raiz, pid, "coleta", n), encoding="utf-8")]
    check("A coleta copiou SÓ as varreduras das 2 passadas",
          sorted(linhas) == ["p2", "p2", "p3"], str(linhas))
    fi = json.load(open(os.path.join(raiz, pid, "ficha.json"), encoding="utf-8"))
    check("A ficha guarda as passadas e a conferência",
          len(fi.get("coletas", [])) == 2 and "conferencia" in fi)
    check("O ambiente novo NÃO fica ativo sozinho (B3)", amb.id_ativo() == "sala")
    check("Fim do mapeamento: Aurora sai do modo mapeamento e o laser desliga",
          not a.modo_mapeamento and a.laser_periodo_s == 0)
    check("Fim do mapeamento: a fita volta a ser a do ambiente ativo e a pose não vale "
          "até 'Localizar na fita'",
          a.v.fita == fita_do_centro((FX, FY, FR), BR) and a.pose_valida() is None
          and "fita" in a.motivo().lower(), a.motivo())

    from slam.mapa_nav import NavStore
    ns = NavStore(os.path.join(raiz, pid, "nav"), sha_novo, 0.5,
                  planta_json=os.path.join(raiz, pid, "planta.json"))
    ns.salvar({"mapa_sha256": sha_novo, "areas": [], "pois": []}, "operador", 0)
    check("Depois de salvar o desenho uma vez (mesmo vazio) → PRONTO (B5)",
          amb.avaliar(pid)["estado"] == "pronto", str(amb.avaliar(pid)))

    # ─── cancelar ───
    ok, _ = mp.iniciar("Quadra", "operador")
    ate({"mapeando"})
    pid2 = mp.estado()["id"]
    ok, msg = mp.cancelar("operador")
    check("Cancelar: a pasta parcial é apagada e nada muda nos ambientes",
          ok and not os.path.exists(os.path.join(raiz, pid2 + ".parcial"))
          and amb.id_ativo() == "sala" and pid2 not in amb.ids(), msg)
    check("Cancelar: Aurora sai do modo mapeamento", not a.modo_mapeamento and not mp.ativo)

    # ─── reinício no meio ───
    mp.iniciar("Patio", "operador"); ate({"mapeando"})
    pid3 = mp.estado()["id"]
    mp_r = Mapeamento(raiz, a, impedimentos_fn=lambda: None, parado_fn=lambda: True,
                      varreduras_dir=vd, clock=c, livre_mb_fn=lambda: 50_000)
    check("Reinício durante a passada 1 → 'interrompido' (o mapa sem salvar se perdeu)",
          mp_r.estado()["fase"] == "interrompido" and mp_r.ativo)
    check("Interrompido: só dá para cancelar (salvar recusado)",
          not mp_r.concluir_mapa("operador")[0])
    mp.concluir_mapa("operador"); ate({"mapa_salvo"})
    mp_r2 = Mapeamento(raiz, a, impedimentos_fn=lambda: None, parado_fn=lambda: True,
                       varreduras_dir=vd, clock=c, livre_mb_fn=lambda: 50_000)
    check("Reinício depois do mapa salvo → continua em 'mapa_salvo' (medir a fita)",
          mp_r2.estado()["fase"] == "mapa_salvo" and mp_r2.estado()["id"] == pid3)
    mp_r2.cancelar("operador")
    a.stop()

    src = open(os.path.join(_ROOT, "slam", "mapeamento.py"), encoding="utf-8").read()
    check("slam/mapeamento.py não move o robô (sem set_speed/GPIO)",
          "set_speed" not in src and "GPIO" not in src)


# ─────────────────────────────────────────────
# 21. OS MAPAS DOS C1 E A NOTA (Etapa B.2 — 02/10/2026)
# Sala de mentira: paredes 6 × 4 m (vistas a 1,45 m e a 22 cm), quatro pés de
# mesa (só a 22 cm) e uma pessoa que aparece em UMA volta só.
# ─────────────────────────────────────────────
def _raios(ox, oy, dirs_rad, segs):
    """Distância até o 1º segmento em cada direção (inf se nenhum)."""
    import numpy as np
    dx, dy = np.cos(dirs_rad), np.sin(dirs_rad)
    melhor = np.full(len(dirs_rad), np.inf)
    for (x1, y1, x2, y2) in segs:
        ex, ey = x2 - x1, y2 - y1
        den = dx * ey - dy * ex
        with np.errstate(divide="ignore", invalid="ignore"):
            t = ((x1 - ox) * ey - (y1 - oy) * ex) / den
            u = ((x1 - ox) * dy - (y1 - oy) * dx) / den
        ok = (np.abs(den) > 1e-12) & (t > 0) & (u >= 0) & (u <= 1)
        melhor = np.where(ok & (t < melhor), t, melhor)
    return melhor


def _quadrado(cx, cy, lado):
    h = lado / 2
    p = [(cx - h, cy - h), (cx + h, cy - h), (cx + h, cy + h), (cx - h, cy + h)]
    return [(p[i][0], p[i][1], p[(i + 1) % 4][0], p[(i + 1) % 4][1]) for i in range(4)]


def _coleta_de_mentira(pasta, *, com_laser=True, com_topo=True, pessoa_em=None,
                       pose_velha_em=None, laser_torto_em=()):
    import numpy as np
    from slam.mapa_c1 import LASER_NO_PONTO, C1_NO_CENTRO, C1_TOPO_NO_CENTRO
    BR = (-0.053, 0.072)

    def _c1(cx, cy, rumo, montagem, segs, sombra):
        """Um C1 montado como o robô diz (posição e giro de /etc/frota.conf):
        assim o teste vale no PC e em qualquer robô."""
        mx, my, mth, _s = montagem
        r = math.radians(rumo)
        ox, oy = cx + mx * math.cos(r) - my * math.sin(r), cy + mx * math.sin(r) + my * math.cos(r)
        ang = np.arange(0, 360, 360 / 400)
        ang = ang[~sombra(ang)]
        d = _raios(ox, oy, np.radians(rumo + mth - ang), segs)
        return [[int(a * 100), int(dd * 1000)] for a, dd in zip(ang, d) if np.isfinite(dd)]
    paredes = [(0, 0, 6, 0), (6, 0, 6, 4), (6, 4, 0, 4), (0, 4, 0, 0)]
    pes = sum([_quadrado(x, y, 0.04) for x, y in ((2.0, 2.0), (2.6, 2.0),
                                                  (2.0, 2.6), (2.6, 2.6))], [])
    pessoa = _quadrado(4.0, 1.0, 0.30)
    os.makedirs(pasta, exist_ok=True)
    k, t = 0, 1000.0
    for n in (2, 3):
        with open(os.path.join(pasta, f"passada_{n}.jsonl"), "w", encoding="utf-8") as f:
            for i in range(40):
                ang_v = 2 * math.pi * i / 40 + (0.07 if n == 3 else 0.0)
                cx, cy = 3.0 + 1.6 * math.cos(ang_v), 2.0 + 1.1 * math.sin(ang_v)
                rumo = math.degrees(ang_v) + 90.0
                k += 1; t += 1.0
                tem_pessoa = pessoa_em == k
                # C1 a 22 cm: paredes + pés (+ pessoa)
                p = _c1(cx, cy, rumo, C1_NO_CENTRO, paredes + pes + (pessoa if tem_pessoa else []),
                        lambda a: (a > 150) & (a < 222))
                # C1 de cima (1,43 m): paredes (+ pessoa); passa por cima dos pés
                topo = _c1(cx, cy, rumo, C1_TOPO_NO_CENTRO, paredes + (pessoa if tem_pessoa else []),
                           lambda a: (a >= 348) | (a <= 20))
                idade, px_, py_ = 0.05, cx, cy
                if pose_velha_em == k:          # pose do Aurora atrasada: diz outro lugar
                    idade, px_, py_ = 0.35, cx + 0.40, cy - 0.40
                # yaw do BNO: gira ao contrário do rumo do Aurora (BNO_SENTIDO = −1)
                reg = {"t": t, "yaw": -rumo, "pose": [px_ * 100, py_ * 100, rumo, idade], "p": p}
                if com_topo:
                    reg["c143"] = {"idade_s": 0.02, "p": topo}
                if com_laser:
                    # o PONTO do Aurora e a origem do laser
                    bx, by = BR
                    px = cx + bx * math.cos(math.radians(rumo)) - by * math.sin(math.radians(rumo))
                    py = cy + bx * math.sin(math.radians(rumo)) + by * math.cos(math.radians(rumo))
                    lx0, ly0, lth, _s = LASER_NO_PONTO
                    ox = px + lx0 * math.cos(math.radians(rumo)) - ly0 * math.sin(math.radians(rumo))
                    oy = py + lx0 * math.sin(math.radians(rumo)) + ly0 * math.cos(math.radians(rumo))
                    la = np.arange(0, 360, 360 / 1800)
                    ld = _raios(ox, oy, np.radians(rumo + la + lth),
                                paredes + (pessoa if tem_pessoa else []))
                    # laser_torto_em: a pose que vem com a volta do laser é velha
                    # (o Aurora lento de 22/10) — a volta cai fora do lugar
                    dx_ = 0.40 if k in laser_torto_em else 0.0
                    reg["a145"] = {"ts": k, "pose": [px + dx_, py - dx_, 1.45, rumo],
                                   "p": [[int(a * 100), int(dd * 1000), 47]
                                         for a, dd in zip(la, ld) if np.isfinite(dd)]}
                f.write(json.dumps(reg) + "\n")
    _ = C1_NO_CENTRO


def test_mapa_c1():
    section("21. OS MAPAS DOS C1 E A NOTA DE QUALIDADE (Etapa B.2, 02/10)")
    try:
        from slam.mapa_c1 import gerar_mapas
    except ImportError as e:
        check("slam/mapa_c1.py existe", False, str(e))
        return
    import numpy as np
    from PIL import Image
    pac = tempfile.mkdtemp(prefix="fase4_c1_")
    with open(os.path.join(pac, "ficha.json"), "w", encoding="utf-8") as f:
        json.dump({"mapa_sha256": "e" * 64}, f)
    _coleta_de_mentira(os.path.join(pac, "coleta"), pessoa_em=7, pose_velha_em=11)
    t0 = time.monotonic()
    r = gerar_mapas(pac, n_nota=12)
    dur = time.monotonic() - t0
    ok_arq = all(os.path.isfile(os.path.join(pac, n)) for n in
                 ("c1_143.png", "c1_143.json", "c1_22.png", "c1_22.json", "c1_145.png"))
    check("Grava os mapas no pacote: 1,43 m e 22 cm (e o 1,45 m do laser, coleta antiga)",
          ok_arq, str(os.listdir(pac)))
    if not ok_arq:
        return
    m145 = json.load(open(os.path.join(pac, "c1_145.json"), encoding="utf-8"))
    m22 = json.load(open(os.path.join(pac, "c1_22.json"), encoding="utf-8"))
    m143 = json.load(open(os.path.join(pac, "c1_143.json"), encoding="utf-8"))
    check("Os mapas levam o sha do mapa do Aurora e a grade de 2 cm",
          m143["mapa_sha256"] == "e" * 64 and m22["res"] == 0.02 and m143["res"] == 0.02
          and m143["altura"] == "1,43 m")

    def paredes_em(meta, png, x, y, raio):
        img = np.array(Image.open(os.path.join(pac, png)))
        c = int((x - meta["min_x"]) / meta["res"]); l = int((meta["max_y"] - y) / meta["res"])
        k = max(1, int(raio / meta["res"]))
        return int((img[max(0, l - k):l + k + 1, max(0, c - k):c + k + 1] == 0).sum())

    check("1,45 m: a parede leste (x = 6 m) está no lugar (≤ 2 cm)",
          paredes_em(m145, "c1_145.png", 6.0, 2.0, 0.02) > 0
          and paredes_em(m145, "c1_145.png", 5.92, 2.0, 0.02) == 0)
    check("1,45 m: os pés de mesa NÃO aparecem (o laser passa por cima)",
          paredes_em(m145, "c1_145.png", 2.0, 2.0, 0.04) == 0)
    check("22 cm: os pés de mesa aparecem (≤ 3 cm)",
          paredes_em(m22, "c1_22.png", 2.0, 2.0, 0.03) > 0
          and paredes_em(m22, "c1_22.png", 2.6, 2.6, 0.03) > 0)
    check("1,43 m (C1 de cima): a parede leste no lugar (≤ 2 cm) e os pés de mesa NÃO aparecem",
          paredes_em(m143, "c1_143.png", 6.0, 2.0, 0.02) > 0
          and paredes_em(m143, "c1_143.png", 5.92, 2.0, 0.02) == 0
          and paredes_em(m143, "c1_143.png", 2.0, 2.0, 0.04) == 0)
    check("Quem passou uma vez só (a pessoa) não vira parede, em nenhum dos três",
          paredes_em(m145, "c1_145.png", 4.0, 1.0, 0.18) == 0
          and paredes_em(m22, "c1_22.png", 4.0, 1.0, 0.18) == 0
          and paredes_em(m143, "c1_143.png", 4.0, 1.0, 0.18) == 0)
    from slam.mapa_c1 import ler_coleta
    lidas = ler_coleta(os.path.join(pac, "coleta"))
    n_c1 = sum("c1" in x for x in lidas[2]); n_topo = sum("c143" in x for x in lidas[2])
    check("Volta com a pose do Aurora velha (0,35 s) NÃO entra no mapa (N4): 39 de 40",
          n_c1 == 39 and n_topo == 39, f"22 cm {n_c1}, 1,43 m {n_topo}")
    nt = r.get("nota_a_frio") or {}
    n143, n22, n2 = nt.get("1,43 m") or {}, nt.get("22 cm") or {}, nt.get("os dois") or {}
    check("A nota a frio vem das voltas REAIS dos C1: 22 cm, 1,43 m e os dois juntos",
          n143.get("n", 0) > 0 and n22.get("n", 0) > 0 and n2.get("n", 0) > 0, str(nt))
    check("Na sala de mentira, a nota a frio é boa (mediana < 3 cm, nenhum erro > 30 cm)",
          n143.get("mediana_cm", 99) < 3 and n2.get("mediana_cm", 99) < 3
          and n143.get("acima_30cm", 1) == 0 and n2.get("acima_30cm", 1) == 0, str(nt))
    na = (r.get("nota") or {}).get("os dois") or {}
    check("A nota PRINCIPAL é acompanhando volta a volta (P2, 23/10): os dois C1, "
          "mediana < 3 cm, sem perdas",
          r.get("nota_modo") == "acompanhando" and 30 <= na.get("n", 0) <= 39
          and na.get("mediana_cm", 99) < 3 and na.get("perdas", 1) == 0
          and na.get("acima_30cm", 1) == 0, str(r.get("nota")))
    check("Gera em tempo razoável (< 2 min; a Pi é mais lenta que o PC)", dur < 120,
          f"{dur:.1f} s")
    from slam.mapa_c1 import _distancia_truncada
    pa = np.zeros((30, 30), bool); pa[10, 10] = True
    dt = _distancia_truncada(pa, 0.02, 0.2)
    check("Distância à parede sem scipy: exata (3-4-5) e truncada no raio",
          abs(dt[13, 14] - 0.10) < 1e-9 and dt[10, 10] == 0 and np.isinf(dt[25, 25]))

    pac2 = tempfile.mkdtemp(prefix="fase4_c1b_")
    with open(os.path.join(pac2, "ficha.json"), "w", encoding="utf-8") as f:
        json.dump({"mapa_sha256": "e" * 64}, f)
    _coleta_de_mentira(os.path.join(pac2, "coleta"), com_laser=False)
    r2 = gerar_mapas(pac2, n_nota=5)
    pj2 = os.path.join(pac2, "planta.json")
    check("Sem o laser do Aurora (desligado desde 01/10): 1,43 m e 22 cm, e a PLANTA sai do C1 de cima",
          r2.get("1,45 m") is None and r2["1,43 m"] is not None and r2["22 cm"] is not None
          and os.path.isfile(pj2)
          and "C1 de 1,43 m" in json.load(open(pj2, encoding="utf-8")).get("origem", ""), str(r2))
    pac3 = tempfile.mkdtemp(prefix="fase4_c1d_")
    with open(os.path.join(pac3, "ficha.json"), "w", encoding="utf-8") as f:
        json.dump({"mapa_sha256": "e" * 64}, f)
    _coleta_de_mentira(os.path.join(pac3, "coleta"), com_laser=False, com_topo=False)
    r3 = gerar_mapas(pac3, n_nota=5)
    check("Sem o C1 de cima: não quebra, diz o motivo e ainda faz o de 22 cm",
          r3["1,43 m"] is None and "C1 de cima" in r3.get("motivo_143", "")
          and r3["22 cm"] is not None and r3.get("planta") is None, str(r3))

    # No pacote e na lista de ambientes
    from slam.ambientes import Ambientes
    raiz = os.path.join(tempfile.mkdtemp(prefix="fase4_c1c_"), "ambientes")
    _pacote(raiz, "lugar", mapa=b"LUGAR")
    fi = os.path.join(raiz, "lugar", "ficha.json")
    d = json.load(open(fi, encoding="utf-8")); d["c1"] = r
    json.dump(d, open(fi, "w", encoding="utf-8"))
    p = Ambientes(raiz).avaliar("lugar")
    pc1 = p.get("c1") or {}
    check("A lista de ambientes mostra os mapas dos C1, a nota acompanhando e a a frio",
          pc1.get("tem_143") is True and pc1.get("nota_modo") == "acompanhando"
          and pc1.get("nota_143_cm") == n143.get("mediana_cm")
          and pc1.get("nota_juntos_cm") == na.get("mediana_cm")
          and pc1.get("nota_frio_juntos_cm") == n2.get("mediana_cm")
          and "planta_aviso" not in pc1, str(pc1))
    d["c1"] = {"1,43 m": {"voltas": 1}, "nota": {"os dois": {"mediana_cm": 4.0}}}
    json.dump(d, open(fi, "w", encoding="utf-8"))
    pv = Ambientes(raiz).avaliar("lugar").get("c1") or {}
    check("Ficha antiga (nota a frio, sem nota_modo) continua lida como antes",
          pv.get("nota_modo") == "a frio" and pv.get("nota_juntos_cm") == 4.0, str(pv))
    # A PLANTA feita da coleta (02/10, depois do SIGSEGV do SDK)
    pj = os.path.join(pac, "planta.json")
    check("O gerador também faz a PLANTA (png + json), com o sha do mapa",
          os.path.isfile(pj) and os.path.isfile(os.path.join(pac, "planta.png"))
          and json.load(open(pj, encoding="utf-8")).get("mapa_sha256") == "e" * 64)
    if os.path.isfile(pj):
        from slam.planejador import Planta, Planejador, LIVRE, OCUPADO, DESCONHECIDO
        mp_ = json.load(open(pj, encoding="utf-8"))
        pt = Planta.de_arquivos(os.path.join(pac, "planta.png"), mp_)

        def cel(x, y):
            return pt.grade[int((mp_["max_y"] - y) / mp_["res"]), int((x - mp_["min_x"]) / mp_["res"])]
        perto_parede = {cel(6.0 + dx, 2.0) for dx in (-0.05, 0.0, 0.05)}
        check("Planta: meio da sala LIVRE, parede OCUPADA (±5 cm), fora da sala DESCONHECIDO",
              cel(3.0, 2.0) == LIVRE and OCUPADO in perto_parede and cel(6.4, 2.0) == DESCONHECIDO,
              f"{cel(3.0, 2.0)} {perto_parede} {cel(6.4, 2.0)}")
        check("Planta: os pés de mesa (só a 22 cm) não entram — como a do Aurora",
              cel(2.0, 2.0) != OCUPADO)
        ex = mp_.get("eixo_paredes_deg", -1) % 90
        check("Planta: o eixo das paredes (0° ou 90°: sala alinhada) e as posições delas (o /mapa usa)",
              min(ex, 90 - ex) < 1.0 and len(mp_.get("paredes", [])) == 2,
              f"eixo {mp_.get('eixo_paredes_deg')}, paredes {mp_.get('paredes')}")
        pts, motivo = Planejador(pt, [], 0.5).planejar((3.0, 2.0), (4.4, 2.6))
        check("O planejador traça rota sobre a planta feita da coleta", pts is not None, str(motivo))

    # P1b (23/10/2026): laser E C1 de cima → as duas, conferidas volta a volta
    mpl = json.load(open(pj, encoding="utf-8"))
    check("P1b: laser coerente com o C1 de cima → a planta sai do LASER (mais nítida), sem aviso",
          "laser" in mpl.get("origem", "") and mpl.get("divergencia_laser_pct") == 0
          and mpl.get("aviso") is None
          and not os.path.isfile(os.path.join(pac, "planta_laser_divergente.png")),
          f"{mpl.get('origem')} {mpl.get('divergencia_laser_pct')} {mpl.get('aviso')}")
    pac4 = tempfile.mkdtemp(prefix="fase4_c1e_")
    with open(os.path.join(pac4, "ficha.json"), "w", encoding="utf-8") as f:
        json.dump({"mapa_sha256": "e" * 64}, f)
    _coleta_de_mentira(os.path.join(pac4, "coleta"), laser_torto_em=set(range(1, 81, 8)))
    r4 = gerar_mapas(pac4, n_nota=3)
    m4 = json.load(open(os.path.join(pac4, "planta.json"), encoding="utf-8"))
    check("P1b: 10 de 80 voltas do laser com a pose velha (Aurora lento) → a planta sai do "
          "C1 de cima, com aviso, e a do laser fica guardada para conferir",
          "C1 de 1,43 m" in m4.get("origem", "") and (m4.get("divergencia_laser_pct") or 0) > 5
          and "divergiu" in (m4.get("aviso") or "")
          and (r4.get("planta") or {}).get("fonte") == "C1 de 1,43 m"
          and os.path.isfile(os.path.join(pac4, "planta_laser_divergente.png")),
          f"{m4.get('origem')} {m4.get('divergencia_laser_pct')} {r4.get('planta')}")
    d = json.load(open(fi, encoding="utf-8")); d["c1"] = r4
    json.dump(d, open(fi, "w", encoding="utf-8"))
    pa = Ambientes(raiz).avaliar("lugar").get("c1") or {}
    check("P1b: a página Ambientes mostra o aviso da planta",
          "divergiu" in (pa.get("planta_aviso") or ""), str(pa))
    src_amb = open(os.path.join(_ROOT, "web", "templates", "ambientes.html"), encoding="utf-8").read()
    check("P1b/P2: ambientes.html mostra a nota acompanhando e o aviso da planta",
          "nota acompanhando" in src_amb and "planta_aviso" in src_amb)

    # L1 (23/10/2026): a planta sem borrões
    from slam.mapa_c1 import _limpar_planta, PLANTA_LIVRE_MIN
    check("L1: célula livre só com 4+ voltas", PLANTA_LIVRE_MIN == 4)
    lv = np.zeros((30, 30), bool); lv[5:25, 5:25] = True
    pa_ = np.zeros((30, 30), bool)
    pa_[2, 2:22] = True                                  # parede comprida (como a da escada)
    pa_[12:14, 12] = True                                # mancha solta de 2 células
    pa_[18:21, 18:21] = True                             # mancha de 9 células (pé de móvel)
    lv[15, 25:28] = True                                 # ponta de livre de 1 célula de largura
    im = _limpar_planta(lv, pa_)
    check("L1: mancha de parede solta < 8 células sai (vira livre onde os feixes passaram)",
          im[12, 12] == 255 and im[13, 12] == 255, f"{im[12, 12]} {im[13, 12]}")
    check("L1: parede comprida e mancha de 9 células ficam",
          (im[2, 2:22] == 0).all() and (im[18:21, 18:21] == 0).all())
    check("L1: ponta de livre de 1 célula vira desconhecido; o miolo segue livre",
          im[15, 27] == 128 and im[10, 10] == 255, f"{im[15, 27]} {im[10, 10]}")

    # PLANTA FINA (27/10/2026): sala sintética de 5,99 × 12,08 m girada 65,5°,
    # paredes em faixas de 8 cm (como a coleta) e um pilar de 15 × 10 cm.
    from PIL import Image
    from slam.planta_fina import gerar_fino
    pacf = tempfile.mkdtemp(prefix="fino_")
    rng = np.random.default_rng(7)
    a_ = math.radians(65.5)
    pts = []
    for u0 in (-2.81, 3.18):
        vv = rng.uniform(-6.0, 6.08, 3000); pts.append((u0 + rng.normal(0, 0.02, 3000), vv))
    for v0 in (-6.0, 6.08):
        uu = rng.uniform(-2.81, 3.18, 1500); pts.append((uu, v0 + rng.normal(0, 0.02, 1500)))
    pu = rng.uniform(0.0, 0.15, 200); pv = rng.uniform(1.0, 1.10, 200); pts.append((pu, pv))
    U = np.concatenate([p[0] for p in pts]); V = np.concatenate([p[1] for p in pts])
    X = U * math.cos(a_) - V * math.sin(a_); Y = U * math.sin(a_) + V * math.cos(a_)
    resf, mnx, mxy = 0.02, X.min() - 0.5, Y.max() + 0.5
    Wf, Hf = int((X.max() + 0.5 - mnx) / resf) + 1, int((mxy - Y.min() + 0.5) / resf) + 1
    imf = np.full((Hf, Wf), 255, np.uint8)
    imf[((mxy - Y) / resf).astype(int), ((X - mnx) / resf).astype(int)] = 0
    Image.fromarray(imf, mode="L").save(os.path.join(pacf, "c1_143.png"))
    json.dump({"res": resf, "min_x": mnx, "max_y": mxy, "largura_px": Wf, "altura_px": Hf,
               "mapa_sha256": "abc"}, open(os.path.join(pacf, "c1_143.json"), "w"))
    rf = gerar_fino(pacf)
    df = json.load(open(os.path.join(pacf, "fino.json"), encoding="utf-8"))
    lu = sorted(t["pos"] for t in df["paredes"] if t["fam"] == "u" and t["ate"] - t["de"] > 5)
    lv_ = sorted(t["pos"] for t in df["paredes"] if t["fam"] == "v" and t["ate"] - t["de"] > 3)
    check("Planta fina: acha o eixo das paredes (65,5° ± 0,3°)",
          rf is not None and abs(df["eixo_deg"] - 65.5) <= 0.3, str(rf))
    check("Planta fina: sala 5,99 × 12,08 m medida a ±1 cm pelo centro das faixas",
          len(lu) == 2 and len(lv_) == 2 and abs((lu[1] - lu[0]) - 5.99) <= 0.01
          and abs((lv_[1] - lv_[0]) - 12.08) <= 0.01, f"{lu} {lv_}")
    check("Planta fina: o traço fica transparente fora das paredes (fino.png RGBA)",
          Image.open(os.path.join(pacf, "fino.png")).mode == "RGBA")
    src_mapa = open(os.path.join(_ROOT, "web", "templates", "mapa.html"), encoding="utf-8").read()
    check("Planta fina: /mapa desenha o fino, encaixa a cada 5 cm e posiciona pelas paredes",
          "/nav/fino.png" in src_mapa and "PASSO = 0.05" in src_mapa and "btnPosicao" in src_mapa)

    # L3 (27/10/2026): fantasma GRUDADO na parede (gente andando ao lado do robô
    # pela porta) — a mancha inteira passa na L2, a célula não.
    from slam.mapa_c1 import PLANTA_FRACAO_MIN
    pa_ = np.zeros((30, 30), bool); vp = np.zeros((30, 30), np.int32); vl = np.full((30, 30), 400, np.int32)
    pa_[2, 2:28] = True; vp[2, 2:28] = 120; vl[2, 2:28] = 200          # parede: 38 %
    pa_[3:20, 15] = True; vp[3:20, 15] = 20                              # fantasma: 20/420 ≈ 5 %
    pa_[3, 2:28] = True; vp[3, 2:28] = 15                                # "espessura" de pose: ~4 %
    lv = np.zeros((30, 30), bool); lv[3:28, 2:28] = True
    im = _limpar_planta(lv, pa_, vp, vl)
    check("L3: fração mínima por célula = 12 %", PLANTA_FRACAO_MIN == 0.12)
    check("L3: fantasma grudado na parede (5 %) e a espessura falsa (4 %) saem; a parede (38 %) fica",
          (im[2, 2:28] == 0).all() and (im[3:20, 15] != 0).all() and (im[3, 5:12] != 0).all(),
          f"parede {int((im[2, 2:28] == 0).sum())}/26 · fantasma {int((im[3:20, 15] == 0).sum())}")

    # L2 (26/10/2026): fantasma de gente que passou na coleta sai da planta
    from slam.mapa_c1 import PLANTA_FANTASMA_MAX
    check("L2: fantasma = parede em menos de 12 % das voltas", PLANTA_FANTASMA_MAX == 0.12)
    pa_ = np.zeros((30, 30), bool); vp = np.zeros((30, 30), np.int32); vl = np.full((30, 30), 280, np.int32)
    pa_[2, 2:22] = True; vp[2, 2:22] = 120; vl[2, 2:22] = 180          # parede: 40 %
    pa_[8:11, 8:12] = True; vp[8:11, 8:12] = 5                         # pessoa: 12 células, ~2 %
    pa_[18:21, 18:22] = True; vp[18:21, 18:22] = 90; vl[18:21, 18:22] = 200   # coluna: ~31 %
    im = _limpar_planta(lv, pa_, vp, vl)
    check("L2: mancha de pessoa (12 células, parede em ~2 % das voltas) sai",
          (im[8:11, 8:12] == 255).all(), str(im[8:11, 8:12]))
    check("L2: parede (40 %) e coluna (31 %) ficam",
          (im[2, 2:22] == 0).all() and (im[18:21, 18:22] == 0).all())
    check("L2: sem as contagens, a mancha de pessoa fica (só L1)",
          (_limpar_planta(lv, pa_)[8:11, 8:12] == 0).all())

    # 26/10/2026: P5 cancelada "algo à frente (bumper)" sem nada na frente. O
    # chanfro célula a célula segurava o GIL 1,1 s e o leitor do C1 transbordava.
    from slam.planejador import _distancia
    def _chanfro_antigo(bl, res):
        d = np.where(bl, 0, 1 << 30).astype(np.int64); h, w = bl.shape
        d[0, :] = 0; d[-1, :] = 0; d[:, 0] = 0; d[:, -1] = 0
        for a_ in range(1, h):
            for c_ in range(1, w - 1):
                d[a_, c_] = min(d[a_, c_], d[a_ - 1, c_] + 3, d[a_ - 1, c_ - 1] + 4, d[a_ - 1, c_ + 1] + 4, d[a_, c_ - 1] + 3)
        for a_ in range(h - 2, -1, -1):
            for c_ in range(w - 2, 0, -1):
                d[a_, c_] = min(d[a_, c_], d[a_ + 1, c_] + 3, d[a_ + 1, c_ - 1] + 4, d[a_ + 1, c_ + 1] + 4, d[a_, c_ + 1] + 3)
        return d.astype(float) / 3.0 * res
    rng = np.random.default_rng(26)
    grades = [rng.random((int(rng.integers(3, 40)), int(rng.integers(3, 40)))) < f
              for f in (0.0, 0.02, 0.1, 0.4) for _ in range(5)]
    check("chanfro em numpy = chanfro célula a célula (20 grades sorteadas)",
          all(np.array_equal(_distancia(g_, 0.05), _chanfro_antigo(g_, 0.05)) for g_ in grades))
    gr = np.zeros((520, 900), bool); gr[100:400, 300] = True
    t0 = time.perf_counter(); _distancia(gr, 0.05); dt_ = time.perf_counter() - t0
    check("chanfro de uma planta de 520×900 em menos de 0,3 s (era ~2 s)", dt_ < 0.3, f"{dt_:.2f} s")
    from config.settings import LIDAR_BUF_MAX_BYTES, LIDAR_FRESH_TIMEOUT_S
    src_b = open(os.path.join(_ROOT, "sensors", "safety_bumper.py"), encoding="utf-8").read()
    src_t = open(os.path.join(_ROOT, "sensors", "c1_topo.py"), encoding="utf-8").read()
    check("leitores dos C1 com fila de 8000 bytes (≤ 0,4 s do C1, abaixo do dado fresco)",
          LIDAR_BUF_MAX_BYTES == 8000 and LIDAR_BUF_MAX_BYTES / 20000 < LIDAR_FRESH_TIMEOUT_S
          and "varreduras(LIDAR_BUF_MAX_BYTES)" in src_b
          and "varreduras(LIDAR_BUF_MAX_BYTES)" in src_t)

    # 26/10/2026: tolerância do vigia (0,42 m) — a rota cola em 0,50 nas viradas
    from config.settings import NAV_MARGEM_M, NAV_TOLERANCIA_M
    from slam.planejador import Planta as _Pt, Planejador as _Pj
    check("Vigia: margem 0,50 e tolerância 0,08 (cancela abaixo de 0,42 m)",
          NAV_MARGEM_M == 0.5 and NAV_TOLERANCIA_M == 0.08)
    sala = np.full((80, 120), 255, np.uint8); sala[[0, -1], :] = 0; sala[:, [0, -1]] = 0
    sala[30:50, 50:70] = 0                                   # mesa de 1 × 1 m
    pt_ = _Pt(sala, {"res": 0.05, "min_x": 0.0, "max_y": 4.0})
    pj_ = _Pj(pt_, [], 0.50, 0.08)
    # mesa ocupa x 2,50–3,50 e y 1,50–2,50; ponto a 0,45 m da borda de baixo
    check("A ~0,45 m da mesa: dentro da margem, mas ainda seguro para o vigia",
          not pj_.livre(3.0, 1.08) and pj_.seguro(3.0, 1.08), f"folga {pj_.folga(3.0, 1.08):.2f}")
    check("A ~0,40 m da mesa: o vigia cancela", not pj_.seguro(3.0, 1.12), f"folga {pj_.folga(3.0, 1.12):.2f}")
    r_, mot_ = pj_.planejar((3.0, 1.08), (5.0, 0.7))
    check("Parado na faixa de tolerância → a rota sai dela primeiro (curta, para longe da mesa)",
          r_ is not None and pj_.livre(*r_[1]) and math.dist(r_[0], r_[1]) <= 0.15
          and pj_.folga(*r_[1]) > pj_.folga(*r_[0]), f"{mot_} {r_[:3] if r_ else None}")
    # 28/10/2026: a missão confere cada trecho com a MESMA regra do planejador.
    from slam.missao import Missao as _Ms
    check("Parado na faixa de tolerância: a missão aceita a reta de saída (não replaneja à toa)",
          r_ is not None and _Ms._reta_livre(pj_, r_[0], r_[1])
          and not _Ms._reta_livre(pj_, (3.0, 1.12), (3.0, 0.9)))
    check("Abaixo do limite (~0,40 m) → recusa planejar, como antes",
          pj_.planejar((3.0, 1.12), (5.0, 0.7))[0] is None)
    check("Sem tolerância (padrão) o planejador é o de antes: na margem recusa",
          _Pj(pt_, [], 0.50).planejar((3.0, 1.08), (5.0, 0.7))[0] is None)
    src_m = open(os.path.join(_ROOT, "slam", "missao.py"), encoding="utf-8").read()
    src_n = open(os.path.join(_ROOT, "slam", "mapa_nav.py"), encoding="utf-8").read()
    src_main = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("O vigia da missão usa o limite com tolerância e diz a distância",
          "plan.seguro(p.x_m, p.y_m)" in src_m and "not plan.livre(p.x_m" not in src_m
          and "self.margem_m, self.tolerancia_m" in src_n and "tolerancia_m=NAV_TOLERANCIA_M" in src_main)

    # --sem-planta: a planta que já existe (com áreas em cima) não é trocada
    with open(pj, "rb") as fh:
        antes_pl = fh.read()
    with open(pj, "ab") as fh:
        fh.write(b" ")                                   # marca a planta atual
    rs = gerar_mapas(pac, n_nota=3, fazer_planta=False)
    check("fazer_planta=False mantém a planta e refaz só os mapas dos C1",
          open(pj, "rb").read() == antes_pl + b" " and rs.get("planta") == "mantida"
          and rs.get("1,43 m"), str(rs.get("planta")))

    from slam.mapeamento import gerar_c1_seguro

    def _quebra(pasta):
        raise RuntimeError("numpy de mentira quebrou")
    g = gerar_c1_seguro(_quebra, pac)
    check("Se gerar os mapas dos C1 falhar, o pacote segue (só sem eles) e o erro fica registrado",
          isinstance(g, dict) and "quebrou" in g.get("erro", ""), str(g))
    src_main = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("main.py entrega o gerador ao mapeamento, num PROCESSO à parte (não segura o loop)",
          "gerar_mapas_fn=lambda pasta: gerar_mapas_em_processo(" in src_main)
    from slam.mapa_c1 import gerar_mapas_em_processo
    for n in os.listdir(pac):
        if n.startswith("c1_"):
            os.remove(os.path.join(pac, n))
    rp = gerar_mapas_em_processo(pac)
    check("O gerador em processo à parte grava os mapas e devolve a nota",
          rp.get("1,43 m") == r.get("1,43 m") and rp.get("22 cm") == r.get("22 cm")
          and (rp.get("nota") or {}).get("os dois", {}).get("mediana_cm", 99) < 3
          and os.path.isfile(os.path.join(pac, "c1_143.png")), str(rp.get("nota")))
    src = open(os.path.join(_ROOT, "slam", "mapa_c1.py"), encoding="utf-8").read()
    check("slam/mapa_c1.py não move o robô (sem set_speed/GPIO)",
          "set_speed" not in src and "GPIO" not in src)

    # O LOCALIZADOR (modo sombra) com os DOIS mapas (22/10/2026, N3)
    from slam.sombra import Rastreador, carregar_grade
    g22s, g143s = carregar_grade(os.path.join(pac, "c1_22")), carregar_grade(os.path.join(pac, "c1_143"))

    def _acompanha(com_topo):
        rs = Rastreador(g22s, g143s if com_topo else None, busca_m=0.35)
        err, primeiro = [], True
        for linha in open(os.path.join(pac, "coleta", "passada_3.jsonl"), encoding="utf-8"):
            j = json.loads(linha)
            x0, y0, r0 = j["pose"][0] / 100, j["pose"][1] / 100, j["pose"][2]
            if primeiro:
                rs.semear(x0, y0, r0, -r0); primeiro = False; continue
            pp = np.array(j["p"], float); tp = np.array(j["c143"]["p"], float)
            topo = (tp[:, 0] / 100, tp[:, 1] / 1000) if com_topo else None
            # o BNO gira ao contrário do rumo do Aurora (BNO_SENTIDO = −1)
            x, y, _r, _e, perdido = rs.passo(pp[:, 0] / 100, pp[:, 1] / 1000, -r0, topo)
            if not perdido:
                err.append(math.hypot(x - x0, y - y0) * 100)
        return err, rs.perdas
    e2, perd2 = _acompanha(True)
    e1, _ = _acompanha(False)
    check("Localizador com os dois mapas acompanha a volta inteira (sem se perder, mediana < 3 cm)",
          perd2 == 0 and len(e2) >= 35 and float(np.median(e2)) < 3,
          f"{len(e2)} voltas, perdas {perd2}, mediana {np.median(e2):.1f} cm")
    check("Sem o C1 de cima, o localizador segue só com o de 22 cm",
          len(e1) >= 35 and float(np.median(e1)) < 3, f"mediana {np.median(e1):.1f} cm")

    # 18/11/2026: o C1 preso num encaixe vizinho (18:52, entre M10 e M5). A busca
    # partindo da última pose DELE (25 cm fora) não volta; partindo da fusão volta.
    regs3 = [json.loads(l) for l in open(os.path.join(pac, "coleta", "passada_3.jsonl"), encoding="utf-8")]
    def _preso(com_centro):
        rs = Rastreador(g22s, g143s, busca_m=0.15)
        err = []
        for j in regs3[10:20]:
            x0, y0, r0 = j["pose"][0] / 100, j["pose"][1] / 100, j["pose"][2]
            rs.semear(x0 + 0.25, y0, r0, -r0)          # preso 25 cm ao lado
            pp = np.array(j["p"], float); tp = np.array(j["c143"]["p"], float)
            centro = (x0 + 0.04, y0 - 0.03) if com_centro else None   # fusão com 5 cm de erro
            x, y, _r, _e, perdido = rs.passo(pp[:, 0] / 100, pp[:, 1] / 1000, -r0,
                                             (tp[:, 0] / 100, tp[:, 1] / 1000), centro)
            err.append(math.hypot(x - x0, y - y0) * 100)
        return err
    e_sem, e_com = _preso(False), _preso(True)
    # (neste mapa da coleta não há encaixe vizinho: a busca de sempre ainda
    # chega perto; o caso de 18:52 só se prova no robô.)
    check("C1 preso 25 cm ao lado: buscando em volta da fusão (5 cm de erro) acha o lugar (< 3 cm) e melhor que da própria pose",
          float(np.median(e_com)) < 3 and max(e_com) < 5 and np.median(e_com) < np.median(e_sem),
          f"com fusão: mediana {np.median(e_com):.1f} / pior {max(e_com):.1f} cm · "
          f"da própria pose: mediana {np.median(e_sem):.1f} cm")

    # 25/11/2026: as rodas seguram de leve (M5–M4 de 24/11). Corredor de mentira:
    # duas paredes compridas (planas ao longo do caminho) e 2 pés de cadeira que
    # mudaram 12 cm de lugar. Sem as rodas, os pés decidem e a pose escorrega;
    # com elas, fica. E com uma parede no fim do corredor (evidência clara), o C1
    # ainda corrige 10 cm de erro das rodas.
    from slam.mapa_c1 import _campo as _campo_c1, C1_NO_CENTRO as _MONT
    def _grade_de(pontos, res=0.02):
        xs, ys = np.array([p[0] for p in pontos]), np.array([p[1] for p in pontos])
        minx, maxy = -3.5, 1.5
        W, H = int(7.0 / res) + 1, int(3.0 / res) + 1
        par = np.zeros((H, W), bool)
        par[((maxy - ys) / res).astype(int), ((xs - minx) / res).astype(int)] = True
        g = {"parede": par, "res": res, "min_x": minx, "max_y": maxy, "largura_px": W, "altura_px": H}
        return g, _campo_c1(g)
    def _volta_de(pontos):
        # pontos no mundo, robô em (0, 0, rumo 0) → (ângulos°, m) do C1 de baixo
        ox, oy, oth, sent = _MONT
        a = np.degrees(np.arctan2([p[1] - oy for p in pontos], [p[0] - ox for p in pontos]))
        d = np.hypot([p[0] - ox for p in pontos], [p[1] - oy for p in pontos])
        return ((a - oth) / sent) % 360.0, d
    paredes = [(x, s) for x in np.arange(-3.0, 3.0, 0.02) for s in (-1.0, 1.0)]
    pes_mapa = [(1.12, 0.5), (1.12, 0.52), (1.14, 0.5), (1.32, 0.5), (1.32, 0.52), (1.34, 0.5)]
    pes_hoje = [(x - 0.12, y) for x, y in pes_mapa]                  # a cadeira andou 12 cm
    vista = [p for p in paredes if abs(p[0]) < 2.5] + pes_hoje
    g_cor = _grade_de(paredes + pes_mapa)
    def _pose(grade, vista, centro, prior):
        rs = Rastreador(grade, None, busca_m=0.15, prior_rodas=prior)
        rs.semear(0.0, 0.0, 0.0, None)
        ang, dist = _volta_de(vista)
        x, y, _r, _e, _p = rs.passo(ang, dist, None, None, centro)
        return x * 100, y * 100
    x_sem, _ = _pose(g_cor, vista, (0.0, 0.0), 0.0)
    x_com, _ = _pose(g_cor, vista, (0.0, 0.0), 1.0)
    check("Corredor plano + cadeira que andou 12 cm: com as rodas segurando de leve a pose fica (≤ 5 cm); sem elas escorrega (> 8 cm)",
          abs(x_com) <= 5 and abs(x_sem) > 8, f"com rodas {x_com:+.1f} cm · sem {x_sem:+.1f} cm")
    fundo = [(2.0, y) for y in np.arange(-0.98, 0.99, 0.02)]
    g_fim = _grade_de(paredes + pes_mapa + fundo)
    x_cor, y_cor = _pose(g_fim, [p for p in paredes if abs(p[0]) < 1.9] + fundo, (0.10, 0.0), 1.0)
    check("...e com uma parede no fim do corredor o C1 ainda corrige 10 cm de erro das rodas (< 3 cm)",
          math.hypot(x_cor, y_cor) < 3, f"{x_cor:+.1f} / {y_cor:+.1f} cm")
    # 27/11/2026 (correção D): uma volta descartada no meio de um giro não pode
    # fazer o localizador esquecer o quanto o BNO girou (Nível 1, V4).
    _rot = lambda pts, a: [(px * math.cos(a) + py * math.sin(a), -px * math.sin(a) + py * math.cos(a)) for px, py in pts]
    _mundo = [p for p in paredes if abs(p[0]) < 1.9] + fundo
    rs_d = Rastreador(g_fim, None, busca_m=0.15)
    rs_d.semear(0.0, 0.0, 0.0, 0.0)
    _lixo = [(0.5 * math.cos(a), 0.5 * math.sin(a)) for a in np.radians(np.arange(0, 360, 9))]
    _a, _d = _volta_de(_lixo)
    _r1 = rs_d.passo(_a, _d, -30.0, None, None)                       # girou 30° e a volta é ruim
    _a, _d = _volta_de(_rot(_mundo, math.radians(30.0)))
    _r2 = rs_d.passo(_a, _d, -30.0, None, None)                       # parou de girar, volta boa
    check("27/11 D: volta descartada no meio de um giro guarda o giro do BNO; a volta seguinte encaixa no rumo certo",
          _r1[4] and not _r2[4] and abs(_r2[2] - 30.0) < 2.0,
          f"1ª perdida={_r1[4]} rumo {_r1[2]:.1f}° · 2ª perdida={_r2[4]} rumo {_r2[2]:.1f}° enc {_r2[3]}")
    rs_d.semear(0.0, 0.0, 0.0, 0.0)
    _r3 = rs_d.passo(np.array([10.0]), np.array([1.0]), -20.0, None, None)   # volta quase vazia
    check("27/11 D: volta sem pontos suficientes também guarda o giro do BNO",
          abs(_r3[2] - 20.0) < 1e-6 and abs(rs_d.pose[2] - 20.0) < 1e-6, f"rumo {_r3[2]:.1f}° · pose {rs_d.pose[2]:.1f}°")
    from slam import sombra as _sombra_mod
    check("O localizador ao vivo usa as rodas de leve por padrão (PRIOR_RODAS 1,0; FROTA_C1_PRIOR_RODAS=0 desliga)",
          Rastreador(g22s).prior_rodas == _sombra_mod.PRIOR_RODAS == 1.0, str(_sombra_mod.PRIOR_RODAS))

    # 17/11/2026: o campo rápido (CampoRapido) dá a MESMA leitura do _amostra
    from slam.sombra import CampoRapido
    from slam.mapa_c1 import _amostra
    rng = np.random.default_rng(3)
    gr, cp = g22s
    wx = gr["min_x"] + rng.uniform(-1.5, gr["largura_px"] * gr["res"] + 1.5, 4000)
    wy = gr["max_y"] - rng.uniform(-1.5, gr["altura_px"] * gr["res"] + 1.5, 4000)
    dif = np.abs(CampoRapido(gr, cp).amostra(wx, wy) - _amostra(gr, cp, wx, wy)).max()
    check("Campo rápido do localizador = o campo de sempre (dentro e fora do mapa)",
          dif < 1e-4, f"diferença máx {dif:.2e}")

    test_sombra_ao_vivo(pac)


def test_sombra_ao_vivo(pac):
    """O LOCALIZADOR C1 AO VIVO (17/11/2026): processo à parte, alimentado volta
    a volta pelo bumper, AO LADO — fantasma no /mapa, sem valer para a missão."""
    section("21b. LOCALIZADOR C1 AO VIVO — processo à parte, fantasma no /mapa (17/11)")
    import numpy as np
    from slam.sombra_proc import SombraAoVivo
    regs = [json.loads(l) for l in open(os.path.join(pac, "coleta", "passada_3.jsonl"), encoding="utf-8")]
    cent = lambda j: (j["pose"][0] / 100, j["pose"][1] / 100, j["pose"][2])
    atual = {"j": regs[0]}
    so = SombraAoVivo(pac, cent(regs[0]),
                      yaw_fn=lambda: -atual["j"]["pose"][2],          # BNO ao contrário do rumo
                      topo_fn=lambda: {"p": atual["j"]["c143"]["p"]},
                      busca_m=0.35)                      # a coleta grava ~1 volta/s
    check("Com os mapas dos C1 e a fita, o localizador fica disponível", so.disponivel)
    sem = SombraAoVivo(tempfile.mkdtemp(), cent(regs[0]))
    check("Ambiente sem os mapas dos C1: não sobe, e diz por quê",
          not sem.disponivel and sem.start() is False and "mapas dos C1" in (sem.erro or ""), sem.erro)
    erros = []
    try:
        so.start()
        t0 = time.monotonic()
        while so.mapas is None and time.monotonic() - t0 < 30:
            time.sleep(0.05)
        check("O processo do localizador sobe e carrega os dois mapas", so.mapas == "22 cm + 1,43 m",
              str(so.mapas or so.erro))
        # 18/11: o filho reexecutava o __main__ (no serviço, o main.py → MotorDriver()).
        # Se reexecutar, o filho recusa e manda erro — e o check acima falha.
        check("O filho nasce SEM reexecutar o __main__ (o main.py criava os motores)",
              so.erro is None and getattr(sys.modules["__main__"], "__file__", None) is not None,
              str(so.erro))
        for j in regs[1:]:
            atual["j"] = j
            scan = [(15, a / 100.0, float(d)) for a, d in j["p"]]
            antes = so.ultima()
            so.offer(scan)
            t1 = time.monotonic()
            # espera a POSE DESTA volta (18/11: o sono fixo de 0,15 s lia a pose
            # da volta anterior quando o PC levava >150 ms por volta)
            while time.monotonic() - t1 < 3.0:
                u = so.ultima()
                if u is not None and u is not antes:
                    break
                time.sleep(0.005)
            u = so.ultima()
            if u is not None and not u[5]:
                x0, y0, _ = cent(j)
                erros.append(math.hypot(u[1] - x0, u[2] - y0) * 100)
        h = so.health()
    finally:
        so.stop()
    check("Ao vivo, a volta inteira acompanha o Aurora (mediana < 4 cm, sem se perder)",
          len(erros) >= 30 and float(np.median(erros)) < 4 and h.get("perdas") == 0,
          f"{len(erros)} poses, mediana {np.median(erros) if erros else 0:.1f} cm, perdas {h.get('perdas')}")
    check("A telemetria 'sombra' traz pose, encaixe, tempo por volta e motivo",
          h.get("tem_pose") and h.get("encaixe") is not None and h.get("ms") is not None
          and "x_cm" in h and "motivo" in h, str(h))
    check("Parado o serviço, o processo do localizador termina",
          so._proc is not None and not so._proc.is_alive())

    class Ruim:
        def offer(self, scan):
            raise RuntimeError("quebrou")
    from sensors.safety_bumper import SafetyBumper
    b = SafetyBumper()
    b.sombra = Ruim()
    try:
        b.feed_scan([(15, 0.0, 3000.0)])
        ok = True
    except Exception:
        ok = False
    check("Localizador com defeito nunca derruba a segurança do bumper", ok)
    src = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("Sem FROTA_POSE_FONTE=c1 o robô sem Aurora segue com NullPoseSource (fantasma só)",
          "pose_source = NullPoseSource()" in src and "bumper.sombra = sombra" in src
          and "args.robot_id not in AURORA_ROBOTS" in src
          and 'elif sombra is not None and POSE_FONTE == "c1":' in src)
    sp = open(os.path.join(_ROOT, "slam", "sombra_proc.py"), encoding="utf-8").read()
    check("slam/sombra_proc.py não move o robô (sem set_speed/GPIO)",
          "set_speed" not in sp and "GPIO" not in sp)
    sv = open(os.path.join(_ROOT, "web", "server.py"), encoding="utf-8").read()
    i = sv.find('"/api/c1/localizar"')
    check("'Localizar na fita (C1)' pede login e o robô parado",
          i > 0 and "@login_required" in sv[i:i + 200] and "parado_fn()" in sv[i:i + 600])
    test_pose_c1()
    test_fusao_c1()


def test_pose_c1():
    """A POSE DA MISSÃO PELOS C1 (18/11/2026, D1–D8): regras do Aurora + vigias."""
    section("21c. POSE DA MISSÃO PELOS C1 — partida na fita, perdido, vigias (18/11)")
    import config.settings as S
    from sensors.pose_source import PoseValidator
    from sensors.pose_c1 import C1PoseSource

    FITA = (1.0, 2.0, 30.0)
    rel = {"t": 100.0}
    clock = lambda: rel["t"]

    class SombraFake:
        on_pose = on_semeou = None
        def health(self):
            return {"ligado": True}
        def semear_fita(self):
            self.on_semeou()
            return True, "semeado"

    def nova(fusao=None):
        sb = SombraFake()
        v = PoseValidator(fita=FITA, fita_tol_m=S.AURORA_FITA_TOL_M, fita_tol_deg=S.AURORA_FITA_TOL_DEG,
                          max_idade_s=S.POSE_MAX_IDADE_S, salto_m=S.POSE_SALTO_M,
                          salto_deg=S.POSE_SALTO_DEG, estavel_s=S.POSE_ESTAVEL_S,
                          aquecimento_s=S.POSE_AQUECIMENTO_S, clock=clock)
        est = {"ticks": 0.0, "yaw": 0.0, "sen": (1, 1)}
        cfg = None
        if fusao is not None:
            import types
            cfg = types.SimpleNamespace(**{k: getattr(S, k) for k in dir(S) if k.isupper()})
            cfg.C1_FUSAO = fusao
        ps = C1PoseSource(sb, v, ticks_fn=lambda: (est["ticks"], est["ticks"]),
                          yaw_fn=lambda: est["yaw"], sentido_fn=lambda: est["sen"],
                          cfg=cfg, clock=clock)
        ps.start()
        rel["t"] += 2.0                       # passa o aquecimento
        return ps, sb, est

    def volta(sb, x, y, r, enc=0.85, perdido=False, dt=0.14):
        rel["t"] += dt
        sb.on_pose(rel["t"], x, y, r, enc, perdido)

    def localizar(ps, sb):
        ps.pedir_partida(lambda: True)
        for _ in range(S.C1_PARTIDA_VOLTAS):
            volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, FITA[2] + 1.0)

    ps, sb, est = nova()
    check("A fonte se apresenta como 'c1' e a missão a vê como disponível",
          ps.fonte == "c1" and ps.health()["fonte"] == "c1")
    check("Antes de localizar na fita, a pose NÃO vale (e diz por quê)",
          ps.pose_valida() is None and ps.motivo() != "", ps.motivo())
    check("'Localizar na fita' com o robô andando é recusado",
          ps.pedir_partida(lambda: False)[0] is False)
    ps.pedir_partida(lambda: True)
    for _ in range(S.C1_PARTIDA_VOLTAS - 1):
        volta(sb, FITA[0], FITA[1], FITA[2])
    check(f"D3: com {S.C1_PARTIDA_VOLTAS - 1} voltas boas ainda não vale",
          ps.pose_valida() is None and "localizando" in (ps.health()["partida"]["passo"] or ""),
          str(ps.health()["partida"]))
    volta(sb, FITA[0], FITA[1], FITA[2])
    check(f"D3: com {S.C1_PARTIDA_VOLTAS} voltas boas seguidas na fita, a pose vale",
          ps.pose_valida() is not None and ps.health()["partida"]["resultado"].startswith("ok"),
          str(ps.health()["partida"]))

    ps, sb, est = nova()
    ps.pedir_partida(lambda: True)
    for i in range(12):
        volta(sb, FITA[0] + 0.30, FITA[1], FITA[2])          # 30 cm fora da fita
    check("D3: localizado 30 cm fora da fita → nunca vale", ps.pose_valida() is None, ps.motivo())
    ps.pedir_partida(lambda: True)
    for i in range(12):
        volta(sb, FITA[0], FITA[1], FITA[2], enc=0.65)        # encaixe fraco
    check("D3: encaixe fraco (0,65) na fita → não vale", ps.pose_valida() is None)
    ps.pedir_partida(lambda: True)
    for i in range(S.C1_PARTIDA_VOLTAS * 2):                  # a cada 3, uma ruim
        volta(sb, FITA[0] + (0.30 if i % 3 == 2 else 0), FITA[1], FITA[2])
    check("D3: as voltas boas têm que ser SEGUIDAS", ps.pose_valida() is None)

    ps, sb, est = nova(fusao=False)          # o salto do D2 só invalida sem fusão (18:25)
    localizar(ps, sb)
    rel["t"] += 0.35
    check("D2: pose com mais de 0,3 s não vale na missão",
          ps.pose_valida(S.POSE_MAX_IDADE_MISSAO_S) is None
          and "velha" in ps.motivo(S.POSE_MAX_IDADE_MISSAO_S))
    volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, FITA[2] + 1.0)
    check("D2: a volta seguinte, fresca, vale de novo", ps.pose_valida(S.POSE_MAX_IDADE_MISSAO_S) is not None)
    est["ticks"] += 0.05 / (S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION)   # rodas andando
    volta(sb, FITA[0] + 0.40, FITA[1], FITA[2], enc=0.9)
    check("D2 (sem fusão): salto de 37 cm numa volta → não vale (instável)",
          ps.pose_valida() is None and "salto" in ps.motivo(), ps.motivo())

    ps, sb, est = nova(fusao=False)
    localizar(ps, sb)
    volta(sb, FITA[0], FITA[1], FITA[2], enc=0.5, perdido=True)
    check("D4 (sem fusão): uma volta perdida → a pose não vale e diz 'se perdeu'",
          ps.pose_valida() is None and "se perdeu" in ps.motivo(), ps.motivo())

    # 26/11 (5 pessoas): UMA volta a 0,577–0,599 cancelava a missão com a pose
    # certa. Com fusão, a volta sem encaixe é ignorada; só 3 s seguidos invalidam.
    ps, sb, est = nova()
    localizar(ps, sb)
    volta(sb, FITA[0], FITA[1], FITA[2], enc=0.595, perdido=True)
    check("D4 (fusão, 26/11): UMA volta sem encaixe (0,595) → a pose CONTINUA valendo",
          ps.pose_valida() is not None and ps.vigias["perdido"] == 0, ps.motivo())
    # (27/11: andando, como na missão — parado, o prazo não corre: correção C)
    for _ in range(17):                                       # 2,4 s sem encaixe
        est["ticks"] += 0.02 / (S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION)
        volta(sb, FITA[0], FITA[1], FITA[2], enc=0.58, perdido=True)
    volta(sb, FITA[0], FITA[1], FITA[2])                       # uma volta boa zera o prazo
    for _ in range(17):
        est["ticks"] += 0.02 / (S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION)
        volta(sb, FITA[0], FITA[1], FITA[2], enc=0.58, perdido=True)
    check("D4 (fusão): 2,4 s ruins + 1 boa + 2,4 s ruins → ainda vale (o prazo é seguido)",
          ps.pose_valida() is not None and ps.vigias["perdido"] == 0, ps.motivo())
    for _ in range(6):                                         # passa de 3 s seguidos
        est["ticks"] += 0.02 / (S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION)
        volta(sb, FITA[0], FITA[1], FITA[2], enc=0.58, perdido=True)
    check("D4 (fusão): sem encaixe 3 s seguidos → não vale e diz 'se perdeu há 3 s'",
          ps.pose_valida() is None and "se perdeu há 3 s" in ps.motivo()
          and ps.vigias["perdido"] == 1, ps.motivo())
    ps.pedir_partida(lambda: True)
    volta(sb, FITA[0], FITA[1], FITA[2], enc=0.5, perdido=True)
    check("D4 (fusão): na partida da fita, uma volta perdida ainda reprova na hora",
          ps.pose_valida() is None and ps.vigias["perdido"] == 2, str(ps.vigias))
    ps, sb, est = nova()
    localizar(ps, sb)
    for _ in range(25):                                        # 3,5 s andando (parado segura: 27/11)
        est["ticks"] += 0.02 / (S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION)
        volta(sb, FITA[0], FITA[1], FITA[2], enc=0.5, perdido=True)
    check("D4: fantasma vermelho (perdido) seguido → a pose não vale e diz 'se perdeu'",
          ps.pose_valida() is None and "se perdeu" in ps.motivo(), ps.motivo())
    for _ in range(10):
        volta(sb, FITA[0], FITA[1], FITA[2])
    check("D4: depois de perdido, voltas boas NÃO devolvem a pose sem a fita",
          ps.pose_valida() is None and ps.vigias["perdido"] == 1)
    localizar(ps, sb)
    check("D4: localizar na fita de novo devolve a pose", ps.pose_valida() is not None)

    # D5: rodas paradas, pose andando sozinha (sem fusão; com fusão, 27/11 abaixo)
    ps, sb, est = nova(fusao=False)
    localizar(ps, sb)
    for k in range(20):                                       # tremor parado, como na fita em 18/11
        volta(sb, FITA[0] + (0.03, -0.025, 0.0, 0.035, -0.01)[k % 5], FITA[1] + (0.02 if k % 3 else -0.02),
              FITA[2] + 1.0)
    check("D5: parado, o tremor de ±3 cm não dispara o vigia", ps.pose_valida() is not None, ps.motivo())
    for k in range(12):
        volta(sb, FITA[0] + 0.02 * (k + 1), FITA[1] + 0.0, FITA[2] + 1.0)   # escorrega 24 cm
    check("D5 (sem fusão): a pose andou > 10 cm com as rodas paradas → não vale",
          ps.pose_valida() is None and ps.vigias["rodas_paradas"] == 1, ps.motivo())

    # 27/11 PARADO É PARADO (Etapa B, pessoas andando perto da base): com o
    # robô parado (sem tique, BNO firme) o C1 escorregou 8–10 cm em 17–95 s, a
    # fusão ia junto e 4 de 6 paradas perderam a pose. Com fusão: congela e só anota.
    k_t = S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION
    ps, sb, est = nova()
    localizar(ps, sb)
    for _ in range(35):                                       # 4,9 s parado
        volta(sb, FITA[0] + 0.01, FITA[1], FITA[2] + 1.0)
    p0 = ps.pose_valida()
    for k in range(40):                                       # escorrega 24 cm devagar
        volta(sb, FITA[0] + 0.01 + 0.005 * (k + 1), FITA[1] - 0.0033 * (k + 1), FITA[2] + 1.0)
    p1 = ps.pose_valida()
    check("27/11 parado é parado: o C1 escorrega 24 cm com o robô parado → a pose CONTINUA valendo",
          p1 is not None and ps.vigias["rodas_paradas"] == 0, f"{ps.motivo()} {ps.vigias}")
    check("27/11: ...e a pose fica onde o robô parou (< 1 cm), não vai atrás do C1",
          p0 is not None and p1 is not None and math.hypot(p1.x_m - p0.x_m, p1.y_m - p0.y_m) < 0.01,
          f"{p0} → {p1}")
    check("27/11: ...e o vigia só anota, uma vez (parado_anotado = 1)",
          ps.vigias["parado_anotado"] == 1, str(ps.vigias))
    for _ in range(30):                                       # 4,2 s com o C1 a 36 cm
        volta(sb, FITA[0] + 0.30, FITA[1] - 0.20, FITA[2] + 1.0)
    check("27/11: parado, o C1 a 36 cm por 4 s não invalida (a discordância só conta andando)",
          ps.pose_valida() is not None and ps.vigias["fusao"] == 0, f"{ps.motivo()} {ps.vigias}")
    for _ in range(40):                                       # 5,6 s sem encaixe
        volta(sb, FITA[0], FITA[1], FITA[2], enc=0.5, perdido=True)
    check("27/11: parado, 5,6 s sem encaixe (alguém colado no robô) → ainda vale",
          ps.pose_valida() is not None and ps.vigias["perdido"] == 0, f"{ps.motivo()} {ps.vigias}")
    for _ in range(30):                                       # andou 30 cm; o C1 continua longe
        est["ticks"] += 0.01 / k_t
        volta(sb, FITA[0] + 0.30, FITA[1] - 0.20, FITA[2] + 1.0)
    check("27/11: ao andar, tudo volta a contar: C1 longe 3 s → não vale (discordância)",
          ps.pose_valida() is None and ps.vigias["fusao"] == 1, f"{ps.motivo()} {ps.vigias}")

    # Andando, sem encaixe 3 s ainda invalida (o prazo de 26/11 continua valendo)
    ps, sb, est = nova()
    localizar(ps, sb)
    for _ in range(35):                                       # parado 4,9 s, congelou
        volta(sb, FITA[0], FITA[1], FITA[2] + 1.0)
    for _ in range(25):                                       # andando, 3,5 s sem encaixe
        est["ticks"] += 0.02 / k_t                     # ~15 cm/s, como na missão
        volta(sb, FITA[0], FITA[1], FITA[2], enc=0.5, perdido=True)
    check("27/11: depois de parado, ANDANDO 3,5 s sem encaixe → não vale (se perdeu)",
          ps.pose_valida() is None and ps.vigias["perdido"] == 1, f"{ps.motivo()} {ps.vigias}")

    # A frenagem que os Hall não contam: nos primeiros ~3 s parado o C1 ainda
    # anda 2–5,5 cm à frente (chegadas ao P1, 27/11) — ali o certo é o C1.
    ps, sb, est = nova()
    localizar(ps, sb)
    ux, uy = math.cos(math.radians(FITA[2])), math.sin(math.radians(FITA[2]))
    for i in range(10):                                       # 30 cm andando
        est["ticks"] += 0.03 / k_t
        volta(sb, FITA[0] + 0.03 * (i + 1) * ux, FITA[1] + 0.03 * (i + 1) * uy, FITA[2] + 1.0)
    for i in range(50):                                       # para; o C1 assenta +6 cm em 2,8 s
        a = 0.30 + min(0.06, 0.003 * (i + 1))
        volta(sb, FITA[0] + a * ux, FITA[1] + a * uy, FITA[2] + 1.0)
    p = ps.pose_valida()
    fr = None if p is None else (p.x_m - FITA[0]) * ux + (p.y_m - FITA[1]) * uy
    check("27/11: nos primeiros 4 s parado a fusão ainda segue o C1 (assenta os 6 cm da frenagem)",
          fr is not None and fr > 0.34, f"frente {fr}")

    # BNO girou sem tique (alguém virou o robô no ar): não é "parado" → regra antiga
    ps, sb, est = nova()
    localizar(ps, sb)
    for _ in range(35):
        volta(sb, FITA[0], FITA[1], FITA[2] + 1.0)
    r = FITA[2] + 1.0
    for _ in range(10):                                       # 15° sem nenhum tique
        est["yaw"] -= 1.5
        r += 1.5
        volta(sb, FITA[0], FITA[1], r)
    for k in range(12):                                       # e a pose escorrega 24 cm
        volta(sb, FITA[0] + 0.02 * (k + 1), FITA[1], r)
    check("27/11: o BNO girou 15° sem tique (virado no ar) → a pose andando sozinha invalida",
          ps.pose_valida() is None and ps.vigias["rodas_paradas"] == 1, f"{ps.motivo()} {ps.vigias}")

    # Toque (27/11, Nível 3): congelado, ele encostou no robô 2 vezes (1–2
    # tiques cada) com o C1 puxado; a pose foi 9 cm atrás do C1, robô no lugar.
    ps, sb, est = nova()
    localizar(ps, sb)
    for _ in range(35):                                       # congelou
        volta(sb, FITA[0], FITA[1], FITA[2] + 1.0)
    p0 = ps.pose_valida()
    for _ in range(3):                                        # 3 toques de 1 tique, C1 puxado 10 cm
        est["ticks"] += 1
        for _ in range(40):
            volta(sb, FITA[0] - 0.08, FITA[1] + 0.06, FITA[2] + 1.0)
    p1 = ps.pose_valida()
    d = None if p0 is None or p1 is None else math.hypot(p1.x_m - p0.x_m, p1.y_m - p0.y_m)
    check("27/11: 3 toques de 1 tique com o C1 puxado 10 cm → a pose anda só o das rodas (< 4 cm)",
          d is not None and d < 0.04, f"andou {d}")
    for _ in range(10):                                       # empurrão de verdade: 11 cm de roda
        est["ticks"] += 0.011 / k_t
        volta(sb, FITA[0] - 0.08, FITA[1] + 0.06, FITA[2] + 1.0)
    check("27/11: ...e um empurrão de 11 cm de roda tira do 'parado' (a fusão volta a seguir o C1)",
          ps._parado is False, f"parado={ps._parado}")

    # 18/11 (3 missões canceladas no 1º giro): giro lento com pulsos e a pose
    # balançando ~11 cm. Rodas param por < 0,5 s entre os pulsos → não é parada.
    ps, sb, est = nova()
    localizar(ps, sb)
    k_t = S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION
    balanco = (0.0, 0.05, 0.11, 0.06, -0.02, 0.08, 0.11, 0.03)
    for i in range(32):
        if i % 3 != 2:                                        # pulso: 2 voltas andando, 1 parada
            est["ticks"] += 1
        est["yaw"] -= 2.0
        volta(sb, FITA[0] + balanco[i % 8], FITA[1] - balanco[(i + 3) % 8] * 0.5, FITA[2] + 1.0 + 2.0 * (i + 1))
    check("D5: giro com pulsos e a pose balançando 11 cm → o vigia NÃO dispara (o caso de 18/11)",
          ps.vigias["rodas_paradas"] == 0, f"{ps.motivo()} {ps.vigias}")
    r_fim = FITA[2] + 1.0 + 64.0
    for i in range(3):                                        # assentando logo depois de parar
        volta(sb, FITA[0] + (0.10, 0.04, 0.0)[i], FITA[1], r_fim)
    for i in range(12):
        volta(sb, FITA[0] + (0.01 if i % 2 else -0.01), FITA[1], r_fim)
    check("D5: a pose assentando 10 cm logo depois do giro (< 0,5 s) → não dispara",
          ps.vigias["rodas_paradas"] == 0 and ps.pose_valida() is not None, f"{ps.motivo()} {ps.vigias}")

    # D5: rodas andando, pose parada (e o caso normal)
    ps, sb, est = nova()
    localizar(ps, sb)
    x = FITA[0]
    k_tick = S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION
    for _ in range(25):                                        # 25 × 3 cm de roda e de pose
        est["ticks"] += 0.03 / k_tick
        x += 0.03 * math.cos(math.radians(FITA[2]))
        volta(sb, x, FITA[1] + (x - FITA[0]) * math.tan(math.radians(FITA[2])), FITA[2] + 1.0)
    check("D5: andando 75 cm com rodas e pose juntas, a pose segue valendo",
          ps.pose_valida() is not None, ps.motivo())
    for _ in range(20):                                        # 60 cm de roda, pose parada
        est["ticks"] += 0.03 / k_tick
        volta(sb, x, FITA[1] + (x - FITA[0]) * math.tan(math.radians(FITA[2])), FITA[2] + 1.0)
    check("D5: as rodas andaram 50 cm e a pose ficou → não vale",
          ps.pose_valida() is None and ps.vigias["rodas_sem_pose"] == 1, ps.motivo())

    # Giro no lugar: rodas contam, pose fica, rumo acompanha o BNO
    ps, sb, est = nova()
    localizar(ps, sb)
    meia = 0.20                                                # meia bitola "real" (< a folgada)
    r = FITA[2] + 1.0
    for _ in range(30):                                        # 90° a 3°/volta
        est["yaw"] -= 3.0                                      # BNO ao contrário do rumo
        r += 3.0
        est["ticks"] += math.radians(3.0) * meia / k_tick
        volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, r)
    check("Giro de 90° no lugar: as rodas contam, mas o vigia não dispara",
          ps.pose_valida() is not None and sum(ps.vigias.values()) == 0, f"{ps.motivo()} {ps.vigias}")

    # 19/11 18:47 (retorno à base cancelado): giro de 176° em pulsos, uma roda
    # patinando (Hall esq. 59 cm × dir. 25 cm). Nos pulsos as rodas contam
    # antes de o BNO girar; o desconto por volta não alcança e o que patinou
    # entrava como "andou". 2 s de reto depois (rodas 10 cm, pose 7 cm) →
    # "rodas 50 cm × pose 7 cm". O giro no lugar já é vigiado pelo D6.
    def giro_que_patina(preso_no_reto):
        ps, sb, est = nova()
        localizar(ps, sb)
        r = FITA[2] + 1.0
        est["sen"] = (1, -1)                                   # giro no lugar
        por_pulso = 0.42 / 22                                  # média das rodas: (59 + 25) / 2 cm
        for _ in range(22):                                    # 22 pulsos de 8° = 176°
            est["ticks"] += por_pulso / k_tick                 # pulso: as rodas contam...
            volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, r)
            est["yaw"] -= 8.0                                  # ...e o corpo gira na volta seguinte
            r += 8.0
            volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, r)
            volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, r)       # entre pulsos
        giro_ok = sum(ps.vigias.values()) == 0
        est["sen"] = (1, 1)                                    # reto
        x, y = FITA[0] + 0.03, FITA[1] - 0.02
        c_, s_ = math.cos(math.radians(r)), math.sin(math.radians(r))
        passos = 25 if preso_no_reto else 10
        for i in range(passos):                                # 1 cm de roda por volta
            est["ticks"] += 0.01 / k_tick
            d = 0.0 if preso_no_reto else 0.007 * (i + 1)      # pose: 7 cm em 10 cm (atraso)
            volta(sb, x + d * c_, y + d * s_, r)
        if preso_no_reto:
            for _ in range(30):                                # mais 30 cm de roda, pose parada
                est["ticks"] += 0.01 / k_tick
                volta(sb, x, y, r)
        return giro_ok, ps
    g_ok, ps = giro_que_patina(False)
    check("D5: giro de 176° em pulsos com roda patinando, depois 10 cm de reto → não dispara (19/11 18:47)",
          g_ok and ps.pose_valida() is not None and ps.vigias["rodas_sem_pose"] == 0,
          f"{ps.motivo()} {ps.vigias}")
    g_ok, ps = giro_que_patina(True)
    check("D5: depois do mesmo giro, preso no reto (55 cm de roda, pose parada) → ainda dispara",
          g_ok and ps.pose_valida() is None and ps.vigias["rodas_sem_pose"] == 1,
          f"{ps.motivo()} {ps.vigias}")

    # 24/11 15:59 (P1 → base, já com o giro fora do D5): o robô chega ao P1,
    # gira 173° e volta PELO MESMO CAMINHO. A régua de 50 cm de roda olhava para
    # um ponto da ida, a 13 cm de onde ele estava → "rodas 50 cm × pose 13 cm".
    # O giro no lugar recomeça a régua no ponto do giro.
    def ida_giro_volta(volta_cm, preso):
        ps, sb, est = nova()
        localizar(ps, sb)
        r = FITA[2] + 1.0
        x, y = FITA[0] + 0.03, FITA[1] - 0.02
        for _ in range(40):                                    # ida: 40 cm, rodas e pose juntas
            est["ticks"] += 0.01 / k_tick
            x += 0.01 * math.cos(math.radians(r))
            y += 0.01 * math.sin(math.radians(r))
            volta(sb, x, y, r)
        est["sen"] = (-1, 1)                                   # giro no lugar, a roda patina
        for _ in range(22):                                    # 22 pulsos de 8° = 176°
            est["ticks"] += (0.42 / 22) / k_tick
            volta(sb, x, y, r)
            est["yaw"] -= 8.0
            r += 8.0
            volta(sb, x, y, r)
            volta(sb, x, y, r)
        est["sen"] = (1, 1)                                    # volta pelo mesmo caminho
        for _ in range(volta_cm):
            est["ticks"] += 0.01 / k_tick
            if not preso:
                x += 0.01 * math.cos(math.radians(r))
                y += 0.01 * math.sin(math.radians(r))
            volta(sb, x, y, r)
        return ps
    ps = ida_giro_volta(30, False)
    check("D5: ida 40 cm, giro de 176°, volta 30 cm pelo mesmo caminho → não dispara (24/11 15:59)",
          ps.pose_valida() is not None and sum(ps.vigias.values()) == 0, f"{ps.motivo()} {ps.vigias}")
    ps = ida_giro_volta(80, False)
    check("D5: ... e a volta segue 80 cm pelo mesmo caminho sem disparar",
          ps.pose_valida() is not None and sum(ps.vigias.values()) == 0, f"{ps.motivo()} {ps.vigias}")
    ps = ida_giro_volta(55, True)
    check("D5: ida, giro e preso logo na volta (55 cm de roda, pose parada) → dispara",
          ps.pose_valida() is None and ps.vigias["rodas_sem_pose"] == 1, f"{ps.motivo()} {ps.vigias}")

    # D6: rumo do C1 fugindo do BNO
    ps, sb, est = nova()
    localizar(ps, sb)
    r = FITA[2] + 1.0
    for _ in range(20):                                        # 2,8 s: o C1 deriva 0,3°/volta = 6°
        r += 0.3
        volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, r)
    check("D6: deriva de ~4° em 2 s entre C1 e BNO → ainda vale", ps.pose_valida() is not None, ps.motivo())
    for _ in range(15):                                        # agora 1°/volta: 14° em 2 s
        r += 1.0
        volta(sb, FITA[0] + 0.03, FITA[1] - 0.02, r)
    check("D6: rumo do C1 diverge > 8° do BNO em 2 s → não vale",
          ps.pose_valida() is None and ps.vigias["giro"] == 1, ps.motivo())

    # 18/11 (4ª missão cancelada no 1º giro, "divergiram 9°"): a pose é a foto
    # da volta; o BNO "de agora" chega 0,12–0,15 s adiante. Com o BNO do meio
    # da volta (que a sombra manda junto), o giro não dispara o vigia.
    def giro_atrasado(com_meio):
        ps, sb, est = nova()
        localizar(ps, sb)
        r, yaw = FITA[2] + 1.0, 0.0
        for i in range(25):                                   # parado 0,7 s, depois 60°/s
            w = 0.0 if i < 5 else 60.0
            r += w * 0.14
            yaw -= w * 0.14
            est["yaw"] = yaw - w * 0.15                       # o BNO de agora, 0,15 s adiante
            rel["t"] += 0.14
            sb.on_pose(rel["t"], FITA[0] + 0.03, FITA[1] - 0.02, r, 0.85, False, yaw if com_meio else None)
        return ps.vigias["giro"]
    check("D6: giro a 60°/s comparado com o BNO de agora (0,15 s adiante) dispara — o erro de 18/11",
          giro_atrasado(False) == 1)
    check("D6: o mesmo giro com o BNO do meio da volta → não dispara", giro_atrasado(True) == 0)
    from slam.sombra_proc import SombraAoVivo
    so = SombraAoVivo(tempfile.mkdtemp(), FITA)
    ys = iter([10.0, 20.0, 170.0, -170.0])
    so._yaw_fn, so._rodando = (lambda: next(ys)), True
    so._entregar = lambda msg, esperar=False: None
    scan = [(15, a * 3.0, 2000.0) for a in range(100)]
    for _ in range(4):
        so.offer(scan)
    meios = [m for _, m in so._yaw_meio]
    check("A sombra calcula o BNO do meio da volta (média com a anterior, atravessando ±180°)",
          meios[0] == 10.0 and abs(meios[1] - 15.0) < 1e-9 and abs(meios[2] - 95.0) < 1e-9
          and abs(abs(meios[3]) - 180.0) < 1e-9, str(meios))

    # A missão e o painel
    from slam.missao import Missao
    check("A missão vê a fonte C1 como localização (disponível)",
          Missao.disponivel.fget(type("M", (), {"pose": ps})()) is True)
    h = ps.health()
    check("A telemetria 'pose' da fonte C1 traz o que o painel lê (fonte, valida, motivo, x/y/rumo, partida)",
          all(k in h for k in ("fonte", "valida", "motivo", "x_cm", "y_cm", "rumo_deg",
                               "idade_s", "partida", "conectado", "vigias", "encaixe")))
    sv = open(os.path.join(_ROOT, "web", "server.py"), encoding="utf-8").read()
    check("O botão 'Localizar' do painel aceita a fonte C1",
          'not in ("aurora", "c1")' in sv)
    src = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("O gravador só grava a pose do Aurora como verdade (nunca a do C1)",
          "pose_fn=pose_source.pose_valida if isinstance(pose_source, AuroraPose) else None" in src)
    pc = open(os.path.join(_ROOT, "sensors", "pose_c1.py"), encoding="utf-8").read()
    check("sensors/pose_c1.py não move o robô (sem set_speed nem motores)",
          "set_speed" not in pc and "motors" not in pc)
    check("Sem FROTA_POSE_FONTE, a fonte C1 fica desligada (padrão vazio)",
          os.environ.get("FROTA_POSE_FONTE", "") != "" or S.POSE_FONTE == "")


def test_fusao_c1():
    """A FUSÃO (18/11/2026): rodas + BNO entre as voltas, o C1 corrige devagar."""
    section("21d. FUSÃO DA POSE C1 — rodas + BNO, C1 corrige, saltos rejeitados (18/11)")
    import tempfile
    import types
    import config.settings as S
    from sensors.pose_source import PoseValidator
    from sensors.pose_c1 import C1PoseSource, BNO_SENTIDO

    FITA = (1.0, 2.0, 30.0)                   # rumo 30° no mapa com o BNO em 0
    rel = {"t": 100.0}
    clock = lambda: rel["t"]
    k_tick = S.ROBOT_WHEEL_CIRCUMFERENCE_M / S.TICKS_PER_REVOLUTION

    class SombraFake:
        on_pose = on_semeou = None
        def health(self):
            return {"ligado": True}
        def semear_fita(self):
            self.on_semeou()
            return True, "semeado"

    def nova(fusao=True, traco_dir=None):
        sb = SombraFake()
        v = PoseValidator(fita=FITA, fita_tol_m=S.AURORA_FITA_TOL_M, fita_tol_deg=S.AURORA_FITA_TOL_DEG,
                          max_idade_s=S.POSE_MAX_IDADE_S, salto_m=S.POSE_SALTO_M,
                          salto_deg=S.POSE_SALTO_DEG, estavel_s=S.POSE_ESTAVEL_S,
                          aquecimento_s=S.POSE_AQUECIMENTO_S, clock=clock)
        est = {"te": 0.0, "td": 0.0, "yaw": 0.0, "sen": (1, 1)}
        cfg = types.SimpleNamespace(**{k: getattr(S, k) for k in dir(S) if k.isupper()})
        cfg.C1_FUSAO = fusao
        ps = C1PoseSource(sb, v, ticks_fn=lambda: (est["te"], est["td"]),
                          yaw_fn=lambda: est["yaw"], sentido_fn=lambda: est["sen"],
                          cfg=cfg, clock=clock, traco_dir=traco_dir)
        ps.start()
        rel["t"] += 2.0
        ps.pedir_partida(lambda: True)
        for _ in range(S.C1_PARTIDA_VOLTAS):
            rel["t"] += 0.14
            sb.on_pose(rel["t"], FITA[0], FITA[1], FITA[2], 0.85, False, est["yaw"])
        return ps, sb, est

    def volta(sb, est, x, y, r=None, dt=0.14):
        rel["t"] += dt
        sb.on_pose(rel["t"], x, y, FITA[2] if r is None else r, 0.85, False, est["yaw"])

    def andar(est, m):
        est["te"] += abs(m) / k_tick
        est["td"] += abs(m) / k_tick

    th = math.radians(FITA[2])
    ux, uy = math.cos(th), math.sin(th)         # para frente
    lx, ly = -uy, ux                            # para a esquerda

    # 1. reta de 1,5 m, o C1 pulando ±8 cm de lado a cada volta
    ps, sb, est = nova()
    check("Depois da partida, a fusão está ligada e a pose vale",
          ps.pose_valida() is not None and ps.health()["fusao"]["ligada"], str(ps.health()["fusao"]))
    d, lat_f, ant = 0.0, [], None
    for i in range(50):
        andar(est, 0.03)
        d += 0.03
        ruido = 0.08 if i % 2 else -0.08
        volta(sb, est, FITA[0] + d * ux + ruido * lx, FITA[1] + d * uy + ruido * ly)
        p = ps.pose_valida(S.POSE_MAX_IDADE_MISSAO_S)
        if p is None:
            break
        lat = (p.x_m - FITA[0]) * lx + (p.y_m - FITA[1]) * ly
        if ant is not None:
            lat_f.append(abs(lat - ant))
        ant = lat
    check("Reta com o C1 pulando ±8 cm de lado: a pose da missão anda lisa (< 2 cm por volta)",
          p is not None and lat_f and max(lat_f) < 0.02,
          f"maior passo lateral {max(lat_f or [0]) * 100:.1f} cm")
    erro = math.hypot(p.x_m - (FITA[0] + d * ux), p.y_m - (FITA[1] + d * uy)) if p else 9
    check("...e termina perto do lugar verdadeiro (< 4 cm)", erro < 0.04, f"{erro * 100:.1f} cm")

    # 2. entre as voltas, a pose anda pelas rodas
    p0 = ps.pose_valida()
    andar(est, 0.05)
    p1 = ps.pose_valida()
    dd = (p1.x_m - p0.x_m) * ux + (p1.y_m - p0.y_m) * uy
    check("Entre duas voltas do C1, a pose da missão anda pelas rodas (5 cm)",
          abs(dd - 0.05) < 0.005, f"{dd * 100:.1f} cm")
    rel["t"] += 0.05
    d += 0.05
    volta(sb, est, FITA[0] + d * ux, FITA[1] + d * uy)

    # 3. o desvio de 14:27: o C1 vai 20 cm para o lado por 2 s e volta
    for i in range(30):
        andar(est, 0.03)
        d += 0.03
        desvio = 0.20 if 3 <= i < 17 else 0.0
        if i in (3, 17):                       # em dois passos de 10 cm (o validador barra 25 cm)
            volta(sb, est, FITA[0] + d * ux + 0.10 * lx, FITA[1] + d * uy + 0.10 * ly, dt=0.07)
        volta(sb, est, FITA[0] + d * ux + desvio * lx, FITA[1] + d * uy + desvio * ly, dt=0.07)
    p = ps.pose_valida()
    lat = (p.x_m - FITA[0]) * lx + (p.y_m - FITA[1]) * ly if p else 9
    check("Desvio de 20 cm do C1 por 2 s (o de 14:27): rejeitado, a pose segue valendo e no lugar",
          p is not None and abs(lat) < 0.04 and ps.f_conta["rejeitadas"] >= 10,
          f"lateral {lat * 100:.1f} cm, rejeitadas {ps.f_conta['rejeitadas']}, {ps.motivo()}")

    # 4. discordância que não acaba → não vale (como D4)
    for i in range(30):
        andar(est, 0.03)
        d += 0.03
        if i == 0:
            volta(sb, est, FITA[0] + d * ux + 0.10 * lx, FITA[1] + d * uy + 0.10 * ly)
            continue
        volta(sb, est, FITA[0] + d * ux + 0.20 * lx, FITA[1] + d * uy + 0.20 * ly)
        if ps.pose_valida() is None:
            break
    check(f"C1 e rodas discordando por {S.C1_FUSAO_DISCORDA_S:.0f} s → a pose não vale e diz por quê",
          ps.pose_valida() is None and ps.vigias["fusao"] == 1 and "discordam" in ps.motivo(),
          ps.motivo())
    check("...e a fusão desliga até a fita de novo", not ps.health()["fusao"]["ligada"])

    # 5. ré e giro no lugar (o sentido vem do último comando)
    ps, sb, est = nova()
    est["sen"] = (-1, -1)
    andar(est, 0.10)
    p = ps.pose_valida()
    dd = (p.x_m - FITA[0]) * ux + (p.y_m - FITA[1]) * uy
    check("De ré (comando negativo nas duas rodas), a pose anda para trás", abs(dd + 0.10) < 0.005,
          f"{dd * 100:.1f} cm")
    volta(sb, est, FITA[0] - 0.10 * ux, FITA[1] - 0.10 * uy)
    p0 = ps.pose_valida()
    est["sen"] = (1, -1)
    est["te"] += 20
    est["td"] += 20
    est["yaw"] = 45.0
    p = ps.pose_valida()
    check("Giro no lugar (rodas em sentidos opostos): não translada; o rumo segue o BNO",
          math.hypot(p.x_m - p0.x_m, p.y_m - p0.y_m) < 0.005
          and abs(((p.rumo_deg - (FITA[2] + BNO_SENTIDO * 45.0)) + 180) % 360 - 180) < 0.5,
          f"andou {math.hypot(p.x_m - p0.x_m, p.y_m - p0.y_m) * 100:.1f} cm, rumo {p.rumo_deg:.1f}")

    # 6. o atraso da volta: andando a 30 cm/s, o C1 entrega a foto de 0,07 s atrás
    ps, sb, est = nova()
    d = 0.0
    for i in range(60):
        andar(est, 0.042)
        d += 0.042
        dv = d - 0.30 * S.C1_FUSAO_ATRASO_S
        volta(sb, est, FITA[0] + dv * ux, FITA[1] + dv * uy)
    p = ps.pose_valida()
    erro = (p.x_m - FITA[0]) * ux + (p.y_m - FITA[1]) * uy - d
    check("Andando a 30 cm/s com o C1 atrasado 0,07 s: a fusão não fica para trás (< 1 cm)",
          abs(erro) < 0.01, f"{erro * 100:+.1f} cm")
    h = ps.health()["fusao"]
    check("A telemetria traz a fusão (aceitas, rejeitadas, diferença)",
          {"ligada", "aceitas", "rejeitadas", "dif_cm"} <= set(h), str(h))

    # 7. desligada por FROTA_C1_FUSAO=0: a pose é a do C1 cru
    ps, sb, est = nova(fusao=False)
    andar(est, 0.05)
    volta(sb, est, FITA[0] + 0.03, FITA[1] + 0.01)
    p = ps.pose_valida()
    check("FROTA_C1_FUSAO=0: a missão recebe o C1 cru (como antes)",
          p is not None and abs(p.x_m - (FITA[0] + 0.03)) < 1e-9)

    # 7b. a missão de 18:25: o C1 escapa 30 cm de lado (dois passos de 15 cm,
    # abaixo do salto) por 1,4 s e VOLTA de uma vez — um salto de 30 cm para o
    # lugar certo. Com fusão, só anotado; sem fusão, o validador barra como antes.
    def escapada(fusao):
        ps, sb, est = nova(fusao=fusao)
        d, vale = 0.0, []
        for i in range(40):
            andar(est, 0.02)
            d += 0.02
            lado = 0.15 if i == 10 else 0.30 if 11 <= i < 24 else 0.0
            volta(sb, est, FITA[0] + d * ux + lado * lx, FITA[1] + d * uy + lado * ly, dt=0.1)
            vale.append(ps.pose_valida(S.POSE_MAX_IDADE_MISSAO_S))
        return ps, d, vale
    ps, d, vale = escapada(True)
    p = vale[-1]
    lat = (p.x_m - FITA[0]) * lx + (p.y_m - FITA[1]) * ly if p else 9
    check("Escapada de 30 cm do C1 que volta num salto (a de 18:25): com fusão a pose vale o tempo todo",
          all(v is not None for v in vale) and abs(lat) < 0.04 and ps.v.saltos >= 1,
          f"saltos {ps.v.saltos}, inválidas {sum(v is None for v in vale)}, lateral {lat * 100:.1f} cm")
    ps, d, vale = escapada(False)
    check("...e sem fusão (FROTA_C1_FUSAO=0) o mesmo salto invalida por 1 s, como antes",
          any(v is None for v in vale[24:]) and ps.v.salto_invalida,
          f"inválidas depois da volta: {sum(v is None for v in vale[24:])}")

    # 7c. a busca do C1 parte da fusão (18/11 18:52)
    ps, sb, est = nova()
    andar(est, 0.10)
    pr = ps.previsao()
    check("A fonte C1 entrega ao localizador a fusão como centro da busca",
          getattr(sb, "previsao_fn", None) == ps.previsao and pr is not None
          and abs(((pr[0] - FITA[0]) * ux + (pr[1] - FITA[1]) * uy) - 0.10) < 0.005
          and ps.health()["fusao"]["previsao"], str(pr))
    ps._zerar_vigias()
    check("...sem fusão ativa (antes da fita ou depois de perder): sem centro, busca de sempre",
          ps.previsao() is None)
    # 27/11: lixeiras perto da base → o Localizar aceitou 13,5 cm (busca solta).
    ps.pedir_partida(lambda: True)
    pr = ps.previsao()
    check("27/11: localizando na fita, o centro da busca é a FITA (não fica solta)",
          pr is not None and abs(pr[0] - FITA[0]) < 1e-9 and abs(pr[1] - FITA[1]) < 1e-9, str(pr))
    for _ in range(S.C1_PARTIDA_VOLTAS):
        volta(sb, est, FITA[0] + 0.04, FITA[1] - 0.03)
    pr = ps.previsao()
    check("27/11: ...e depois de localizado o centro volta a ser a fusão (que parte da fita)",
          pr is not None and abs(pr[0] - FITA[0]) < 0.005 and abs(pr[1] - FITA[1]) < 0.005, str(pr))
    # CORREÇÃO C (27/11, 10 Localizar com lixeiras perto): o C1 via dois lugares
    # iguais (o certo e um falso 10–15 cm à frente); aceitou o falso 2 vezes e
    # uma vez pulou para ele 3 s depois de localizar (a pose foi junto, perdeu).
    ps, sb, est = nova()
    ps.pedir_partida(lambda: True)
    for _ in range(S.C1_PARTIDA_VOLTAS):                      # C1 no lugar falso, 11 cm à frente
        volta(sb, est, FITA[0] + 0.11 * ux, FITA[1] + 0.11 * uy)
    p = ps.pose_valida()
    check("27/11 C: o C1 no lugar falso (11 cm, dentro da tolerância) → a pose parte DA FITA",
          p is not None and math.hypot(p.x_m - FITA[0], p.y_m - FITA[1]) < 0.005, str(p))
    ps, sb, est = nova()                                      # localizado no lugar certo
    for _ in range(25):                                       # 3,5 s: o C1 pula 12 cm à frente
        volta(sb, est, FITA[0] + 0.12 * ux, FITA[1] + 0.12 * uy)
    p = ps.pose_valida()
    check("27/11 C: logo depois de localizar o C1 pula 12 cm → a pose fica na fita e vale (congela já)",
          p is not None and math.hypot(p.x_m - FITA[0], p.y_m - FITA[1]) < 0.005
          and ps.vigias["rodas_paradas"] == 0, f"{p} {ps.vigias}")
    for _ in range(10):                                       # andou 30 cm de verdade
        andar(est, 0.03)
        volta(sb, est, FITA[0] + 0.12 * ux, FITA[1] + 0.12 * uy)
    check("27/11 C: ...e ao andar de verdade a regra volta ao normal (não está mais 'parado')",
          ps._parado is False and ps._congela_ja is False, f"parado={ps._parado}")
    ps, sb, est = nova(fusao=False)
    check("...e com FROTA_C1_FUSAO=0 o localizador nem recebe o centro",
          getattr(sb, "previsao_fn", None) is None)
    src_sp = open(os.path.join(_ROOT, "slam", "sombra_proc.py"), encoding="utf-8").read()
    check("O localizador ao vivo manda o centro da fusão a cada volta para o processo",
          '("volta", t, yaw, ang, dist, topo, centro)' in src_sp
          and "rs.passo(np.asarray(ang), np.asarray(dist), yaw, topo, centro)" in src_sp)

    # 8. o traço C1 cru × fusão
    with tempfile.TemporaryDirectory() as td:
        ps, sb, est = nova(traco_dir=td)
        andar(est, 0.03)
        volta(sb, est, FITA[0] + 0.03 * ux, FITA[1] + 0.03 * uy)
        rel["t"] += 0.14
        sb.on_pose(rel["t"], FITA[0], FITA[1], FITA[2], 0.583, True, est["yaw"])
        ps._traco.close()
        arqs = [a for a in os.listdir(td) if a.startswith("fusao_")]
        linhas = open(os.path.join(td, arqs[0]), encoding="utf-8").read().splitlines() if arqs else []
        check("Cada volta vai para fusao_*.csv (C1 cru × fusão)",
              len(linhas) == 3 and linhas[0].startswith("hora,t,c1_x_cm"), str(linhas[:2]))
        cab = linhas[0].split(",") if linhas else []
        ult = dict(zip(cab, linhas[-1].split(","))) if len(linhas) == 3 else {}
        boa = dict(zip(cab, linhas[1].split(","))) if len(linhas) == 3 else {}
        check("26/11: o traço grava o encaixe e marca a volta sem encaixe (perdido=1, sem dif)",
              boa.get("encaixe") == "0.85" and boa.get("perdido") == "0"
              and ult.get("encaixe") == "0.583" and ult.get("perdido") == "1"
              and ult.get("aceita") == "0" and ult.get("dif_cm") == "", str(ult))
    with tempfile.TemporaryDirectory() as td:
        ps, sb, est = nova(traco_dir=td)
        andar(est, 0.10)                                      # anda (a correção C congela já ao localizar)
        volta(sb, est, FITA[0] + 0.10 * ux, FITA[1] + 0.10 * uy)
        for _ in range(35):                                   # 4,9 s parado
            volta(sb, est, FITA[0] + 0.10 * ux, FITA[1] + 0.10 * uy)
        ps._traco.close()
        arqs = [a for a in os.listdir(td) if a.startswith("fusao_")]
        linhas = open(os.path.join(td, arqs[0]), encoding="utf-8").read().splitlines() if arqs else []
        cab = linhas[0].split(",") if linhas else []
        pri = dict(zip(cab, linhas[1].split(","))) if len(linhas) > 2 else {}
        ult = dict(zip(cab, linhas[-1].split(","))) if len(linhas) > 2 else {}
        check("27/11: o traço marca as voltas com o robô parado de verdade (parado=1 só depois de 4 s)",
              cab[-1:] == ["parado"] and pri.get("parado") == "0" and ult.get("parado") == "1",
              f"{pri} {ult}")

    # 9. o sentido no motor_driver (só anotação)
    from core.motor_driver import MotorDriver
    m = MotorDriver()
    try:
        s0 = m.sentido
        m.set_speed(10, -10)
        s1 = m.sentido
        m.stop()
        s2 = m.sentido
        m.set_speed(-8, -8)
        s3 = m.sentido
        m.set_speed(0.5, 9)
        s4 = m.sentido
    finally:
        m.stop()
    check("motor_driver anota o sentido do último comando de cada roda (parado mantém)",
          s0 == (1, 1) and s1 == (1, -1) and s2 == (1, -1) and s3 == (-1, -1) and s4 == (-1, 1),
          f"{s0} {s1} {s2} {s3} {s4}")
    src = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("main.py liga a fusão com o sentido dos motores e grava o traço",
          'sentido_fn=lambda: getattr(motors, "sentido", (1, 1))' in src
          and "traco_dir=MISSAO_TRACO_DIR)" in src)


# ─────────────────────────────────────────────
# 22. O PASSO A PASSO NO PAINEL (Etapa B.3 — 02/10/2026)
# ─────────────────────────────────────────────
def test_painel_mapeamento():
    section("22. MAPEAR PELO PAINEL — rotas e página (Etapa B.3, 02/10)")
    from core.motor_driver import MotorDriver
    from web.server import create_app

    class _MapFake:
        def __init__(self):
            self.chamadas, self.ativo, self.recusar = [], False, None

        def estado(self):
            return {"fase": "mapeando" if self.ativo else None, "ultimo": None}

        def _faz(self, nome, *a):
            self.chamadas.append((nome,) + a)
            if self.recusar:
                return False, self.recusar
            return True, f"{nome} ok"

        def iniciar(self, nome, quem): return self._faz("iniciar", nome, quem)
        def concluir_mapa(self, quem): return self._faz("concluir_mapa", quem)
        def medir_fita(self, quem): return self._faz("medir_fita", quem)
        def iniciar_coleta(self, quem): return self._faz("iniciar_coleta", quem)
        def terminar_coleta(self, quem): return self._faz("terminar_coleta", quem)
        def concluir(self, quem): return self._faz("concluir", quem)
        def cancelar(self, quem): return self._faz("cancelar", quem)

    mf = _MapFake()

    class _Mot(MotorDriver):
        paradas = 0

        def stop(self):
            _Mot.paradas += 1
            return super().stop()
    try:
        app = create_app(motors=_Mot(), state={"robot_id": 1}, mapeamento=mf)
    except TypeError as e:
        check("create_app aceita o mapeamento", False, str(e))
        return
    cl = app.test_client()
    check("GET /api/mapeamento sem login → 401", cl.get("/api/mapeamento").status_code == 401)
    r = cl.post("/api/mapeamento/iniciar", json={"nome": "Quadra"})
    check("POST /api/mapeamento/iniciar sem login → 401 e nada é chamado",
          r.status_code == 401 and not mf.chamadas)
    cl.post("/login", data={"usuario": "operador", "senha": _SENHA})
    d = cl.get("/api/mapeamento").get_json()
    check("GET /api/mapeamento com login → estado", d.get("ok") and "estado" in d, str(d))
    r = cl.post("/api/mapeamento/iniciar", json={"nome": "Quadra"})
    check("Iniciar passa o nome e quem pediu",
          r.status_code == 200 and mf.chamadas[-1] == ("iniciar", "Quadra", "operador"))
    for acao in ("concluir_mapa", "medir_fita", "iniciar_coleta", "terminar_coleta",
                 "concluir", "cancelar"):
        r = cl.post(f"/api/mapeamento/{acao}")
        check(f"POST /api/mapeamento/{acao} chama o passo", r.status_code == 200
              and mf.chamadas[-1][0] == acao, str(r.status_code))
    mf.recusar = "agora não: o passo atual é 'mapeando'"
    r = cl.post("/api/mapeamento/medir_fita")
    check("Passo recusado → 409 com o motivo",
          r.status_code == 409 and "agora não" in r.get_json().get("msg", ""))
    mf.recusar = None
    check("Ação desconhecida → 404", cl.post("/api/mapeamento/apagar_tudo").status_code == 404)
    mf.ativo = True
    n0 = len(mf.chamadas)
    r = cl.post("/api/stop")
    check("PARAR durante o mapeamento para os motores e NÃO cancela o mapeamento",
          r.status_code == 200 and _Mot.paradas >= 1 and len(mf.chamadas) == n0 and mf.ativo)
    html = cl.get("/ambientes").get_data(as_text=True)
    check("A página Ambientes tem o passo a passo do mapeamento",
          "Novo ambiente" in html and "/api/mapeamento" in html)
    app2 = create_app(motors=MotorDriver(), state={"robot_id": 2})
    c2 = app2.test_client()
    c2.post("/login", data={"usuario": "operador", "senha": _SENHA})
    r = c2.post("/api/mapeamento/iniciar", json={"nome": "X"})
    check("Robô sem mapeamento (sem Aurora) → 404, sem quebrar",
          r.status_code == 404 and c2.get("/api/mapeamento").status_code == 404)

    # ─── rascunho → pronto sem reiniciar, quando só faltava o desenho ───
    from slam.ambientes import Ambientes, resolver, promover_se_pronto
    raiz = os.path.join(tempfile.mkdtemp(prefix="fase4_b3_"), "ambientes")
    sha = _pacote(raiz, "novo", mapa=b"NOVO", desenho=False)
    amb = Ambientes(raiz)
    amb.pedir_troca("novo", "operador", missao_ativa=False, editando=False, andando=False)
    LEG = {"mapa": None, "mapa_sha256": None, "fita": None, "planta_json": None, "nav_dir": None}
    AMB = resolver(amb, LEG)
    check("Antes do desenho: rascunho e missão indisponível",
          AMB["ambiente"]["estado"] == "rascunho" and AMB["missao_motivo"])
    check("Sem salvar nada: continua rascunho", promover_se_pronto(amb, AMB) is False
          and AMB["missao_motivo"])
    from slam.mapa_nav import NavStore
    NavStore(AMB["nav_dir"], sha, 0.5, planta_json=AMB["planta_json"]).salvar(
        {"mapa_sha256": sha, "areas": [], "pois": []}, "operador", 0)
    check("Desenho salvo → vira pronto e a missão libera, SEM reiniciar",
          promover_se_pronto(amb, AMB) is True and AMB["missao_motivo"] is None
          and AMB["ambiente"]["estado"] == "pronto")
    sha2 = _pacote(raiz, "semfita", mapa=b"SF", fita=None, desenho=False)
    amb.pedir_troca("semfita", "operador", missao_ativa=False, editando=False, andando=False)
    AMB2 = resolver(amb, LEG)
    fi = os.path.join(raiz, "semfita", "ficha.json")
    d = json.load(open(fi, encoding="utf-8")); d["fita"] = [1.0, 2.0, 3.0]
    json.dump(d, open(fi, "w", encoding="utf-8"))
    NavStore(AMB2["nav_dir"], sha2, 0.5, planta_json=AMB2["planta_json"]).salvar(
        {"mapa_sha256": sha2, "areas": [], "pois": []}, "operador", 0)
    check("Se a FITA mudou depois da partida do serviço → NÃO promove (precisa reiniciar)",
          promover_se_pronto(amb, AMB2) is False and AMB2["missao_motivo"])
    src = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("main.py confere a promoção no laço do mapeamento e passa o mapeamento ao painel",
          "promover_se_pronto(" in src and "mapeamento=mapeamento" in src)



# ─────────────────────────────────────────────
# 23. "RODAS PARADAS" AMOSTRADAS SEMPRE (achado na bancada de 02/10)
# O teste só contava quando alguém perguntava: depois de andar, o 1º clique
# ("Começar a mapear", "Medir a fita", "Concluir", "Usar este ambiente") era
# SEMPRE recusado com o robô parado; o 2º passava.
# ─────────────────────────────────────────────
def test_rodas_paradas():
    section("23. RODAS PARADAS — amostradas sempre, não só quando perguntam (02/10)")
    try:
        from core.rodas_paradas import RodasParadas
    except ImportError as e:
        check("core/rodas_paradas.py existe", False, str(e))
        return
    cont = [100, 200]
    c = Relogio()
    rp = RodasParadas(lambda: tuple(cont), janela_s=0.5, clock=c)
    for _ in range(5):
        rp.amostrar(); c.anda(0.1)
    cont[0] += 40                                  # andou um pouco…
    for _ in range(30):                            # …e parou há 3 s, com o laço amostrando
        rp.amostrar(); c.anda(0.1)
    check("Parado há 3 s (amostrado sempre): a 1ª pergunta já diz PARADO", rp() is True)
    cont[1] += 3; rp.amostrar(); c.anda(0.2); rp.amostrar()
    check("Roda girou há 0,2 s → NÃO parado", rp() is False)
    for _ in range(4):
        c.anda(0.1); rp.amostrar()
    check("0,6 s sem pulso → parado de novo", rp() is True)
    cont[0] += 1
    check("Pulso entre amostras é visto na pergunta (nunca diz parado com a roda girando)",
          rp() is False)
    src = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    check("main.py amostra as rodas continuamente (no laço de 10 Hz)",
          "_rodas_paradas.amostrar()" in src)


def test_fita_nova():
    section("25. FITA NOVA num ambiente pronto — medir, conferir, gravar (29/10)")
    try:
        from slam.nova_fita import NovaFita
        from slam.ambientes import Ambientes
    except ImportError as e:
        check("slam/nova_fita.py existe", False, str(e))
        return
    from sensors.pose_source import fita_do_centro
    from core.motor_driver import MotorDriver
    from web.server import create_app

    raiz = os.path.join(tempfile.mkdtemp(prefix="fase4_fita_"), "ambientes")
    sha_sala = _pacote(raiz, "sala", nome="Sala", mapa=b"SALA", fita=(FX, FY, FR))
    _pacote(raiz, "outra", nome="Outra", mapa=b"OUTRA")
    amb = Ambientes(raiz)
    amb.pedir_troca("sala", "operador", missao_ativa=False, editando=False, andando=False)
    BR = (-0.053, 0.072)
    centro_antigo = fita_do_centro((FX, FY, FR), BR)
    m = Mundo()
    m.reloc_pose = (FX + 0.50, FY + 0.10, FR + 20.0)        # a fita nova, no mesmo mapa
    a = fonte(m, os.path.join(raiz, "sala", "mapa.stcm"), sha_sala, fita=centro_antigo, braco_m=BR)
    a.start()
    esperar(lambda: a._conectado)

    class _Planta:
        def __init__(self): self.fora = False
        def celula(self, x, y): return (0, 0)
        def dentro(self, l, c): return not self.fora

    class _Plan:
        def __init__(self):
            self.pl, self.margem_m, self.f = _Planta(), 0.50, 0.80
        def folga(self, x, y): return self.f
        def seguro(self, x, y): return self.f >= 0.45
    plan = _Plan()
    imp = {"msg": None}
    parado = {"v": True}
    nf = NovaFita(amb, a, impedimentos_fn=lambda: imp["msg"], parado_fn=lambda: parado["v"],
                  braco_m=BR, plan_fn=lambda: plan, fita_tol=(0.02, 1.0))

    def ate(fases, limite=5.0):
        return esperar(lambda: (nf.tick() or True) and nf.estado()["fase"] in fases, limite)

    def ficha():
        return json.load(open(os.path.join(raiz, "sala", "ficha.json"), encoding="utf-8"))

    check("Sem medida: confirmar e descartar recusados",
          not nf.confirmar("operador")[0] and not nf.descartar("operador")[0])
    imp["msg"] = "há uma missão em curso — termine ou pare antes"
    ok, msg = nf.medir("operador")
    check("Medir recusado com missão em curso (diz o motivo)", not ok and "missão" in msg, msg)
    imp["msg"] = None
    parado["v"] = False
    ok, msg = nf.medir("operador")
    check("Medir recusado com o robô andando", not ok and "parado" in msg, msg)
    parado["v"] = True

    ok, msg = nf.medir("operador")
    check("Medir: aceito → 'medindo'", ok and nf.estado()["fase"] == "medindo", msg)
    check("Medir de novo durante a medida → recusado", not nf.medir("operador")[0])
    check("A medida termina em 'medida'", ate({"medida"}), str(nf.estado()))
    e = nf.estado()
    nv = e.get("nova") or [0, 0, 0]
    check("A fita nova é o PONTO DO AURORA medido (convenção da ficha)",
          abs(nv[0] - (FX + 0.50)) < 0.002 and abs(nv[1] - (FY + 0.10)) < 0.002
          and abs(nv[2] - (FR + 20.0)) < 0.2, str(nv))
    check("Distância e giro em relação à antiga (51 cm, 20°)",
          abs((e.get("distancia_cm") or 0) - 51.0) < 0.5 and abs((e.get("rumo_dif_deg") or 0) - 20.0) < 0.3,
          f"{e.get('distancia_cm')} cm, {e.get('rumo_dif_deg')}°")
    check("Folga e margem do lugar novo informadas", e.get("folga_cm") == 80 and e.get("margem_cm") == 50,
          f"{e.get('folga_cm')} / {e.get('margem_cm')}")
    c = nf.centro_pendente()
    cn = fita_do_centro(nv, BR)
    check("O /mapa recebe o CENTRO do robô na fita nova",
          c is not None and abs(c[0] - cn[0]) < 1e-3 and abs(c[1] - cn[1]) < 1e-3, str(c))
    check("Medir NÃO troca a fita do validador (só a confirmação troca)",
          tuple(a.v.fita) == tuple(centro_antigo), str(a.v.fita))
    check("Até confirmar ou descartar, a pose não vale (sem missão)",
          a.pose_valida() is None and "fita nova" in a.motivo(), a.motivo())
    check("A1: depois de medir o Aurora fica no SÓ LOCALIZAÇÃO",
          bool(m.modos) and m.modos[-1] == "localizacao", str(m.modos))
    check("Com fita nova pendente, medir de novo → recusado (confirme ou descarte)",
          not nf.medir("operador")[0])

    ok, msg = nf.descartar("operador")
    check("Descartar: nada gravado na ficha",
          ok and nf.estado()["fase"] is None and ficha()["fita"] == [FX, FY, FR], msg)
    check("Descartar: nada de fita pendente no /mapa", nf.centro_pendente() is None)

    m.deriva = 0.01
    nf.medir("operador")
    ate({None})
    u = nf.estado()["ultimo"] or {}
    check("Medidas que discordam → recusado, sem fita pendente",
          not u.get("ok", True) and "discord" in u.get("msg", ""), str(u))
    m.deriva = 0.0

    plan.f = 0.30
    nf.medir("operador")
    ate({None})
    u = nf.estado()["ultimo"] or {}
    check("Centro do robô colado em parede/área (dentro do limite do vigia) → recusado",
          not u.get("ok", True) and "30 cm" in u.get("msg", ""), str(u))
    plan.f = 0.80
    plan.pl.fora = True
    nf.medir("operador")
    ate({None})
    u = nf.estado()["ultimo"] or {}
    check("Fita nova fora da planta → recusado (Aurora no lugar errado?)",
          not u.get("ok", True) and "fora da planta" in u.get("msg", ""), str(u))
    plan.pl.fora = False

    nf.medir("operador")
    ate({"medida"})
    imp["msg"] = "o editor de áreas está aberto — feche antes"
    ok, msg = nf.confirmar("operador")
    check("Confirmar recusado com o editor aberto", not ok and "editor" in msg, msg)
    imp["msg"] = None
    ok, msg = nf.confirmar("operador")
    f = ficha()
    check("Confirmar: a ficha ganha a fita nova", ok and abs(f["fita"][0] - (FX + 0.50)) < 0.002, msg)
    check("Confirmar: a antiga fica guardada na ficha (fitas_antigas)",
          (f.get("fitas_antigas") or [{}])[-1].get("fita") == [FX, FY, FR]
          and f["fitas_antigas"][-1].get("trocada_por") == "operador", str(f.get("fitas_antigas")))
    check("Confirmar: cópia da ficha de antes na pasta do ambiente",
          any(n.startswith("ficha.antes-fita-") for n in os.listdir(os.path.join(raiz, "sala"))))
    check("O ambiente continua pronto, com o mesmo mapa",
          amb.avaliar("sala")["estado"] == "pronto" and amb.avaliar("sala")["mapa_sha256"] == sha_sala)
    check("Trocar a fita de um ambiente que NÃO é o ativo → recusado",
          not amb.trocar_fita("outra", [0.0, 0.0, 0.0], "operador")[0])
    check("Fita inválida → recusado", not amb.trocar_fita("sala", [0.0, "x", 0.0], "operador")[0])
    a.modo_mapeamento = True
    ok, msg = a.pedir_trabalho("medir_fita_nova", lambda: True, tol_m=0.02, tol_deg=1.0)
    check("Aurora em modo mapeamento → medir a fita nova recusado", not ok and "mapeamento" in msg, msg)
    a.modo_mapeamento = False
    a.stop()
    nf_sem = NovaFita(amb, None, impedimentos_fn=lambda: None, parado_fn=lambda: True, braco_m=BR)
    check("Robô sem Aurora → medir recusado", not nf_sem.medir("operador")[0])

    # ─── rotas e páginas ───
    class _NfFake:
        aurora = object()
        def __init__(self): self.chamadas = []
        def estado(self): return {"fase": "medida", "ultimo": None}
        def centro_pendente(self): return [1.0, 2.0, 30.0]
        def _faz(self, n, q): self.chamadas.append(n); return True, n + " ok"
        def medir(self, q): return self._faz("medir", q)
        def confirmar(self, q): return self._faz("confirmar", q)
        def descartar(self, q): return self._faz("descartar", q)
    fake, reinicios = _NfFake(), []
    app = create_app(motors=MotorDriver(), state={"robot_id": 1}, nova_fita=fake,
                     reiniciar_fn=lambda: reinicios.append(1))
    cl = app.test_client()
    check("GET /api/fita_nova sem login → 401", cl.get("/api/fita_nova").status_code == 401)
    check("POST /api/fita_nova/medir sem login → 401 e nada chamado",
          cl.post("/api/fita_nova/medir").status_code == 401 and not fake.chamadas)
    cl.post("/login", data={"usuario": "operador", "senha": _SENHA})
    check("GET /api/fita_nova com login → estado", bool(cl.get("/api/fita_nova").get_json().get("ok")))
    r = cl.post("/api/fita_nova/medir")
    check("Medir pela rota chama o passo e NÃO reinicia",
          r.status_code == 200 and fake.chamadas == ["medir"] and not reinicios)
    r = cl.post("/api/fita_nova/confirmar")
    check("Confirmar pela rota grava e REINICIA o serviço",
          r.status_code == 200 and fake.chamadas[-1] == "confirmar" and reinicios == [1])
    check("Ação desconhecida → 404", cl.post("/api/fita_nova/apagar").status_code == 404)
    html = cl.get("/ambientes").get_data(as_text=True)
    check("A página Ambientes tem a fita nova", "Medir a fita nova" in html and "/api/fita_nova" in html)
    html = cl.get("/mapa").get_data(as_text=True)
    check("O /mapa desenha a fita nova pendente", "fita_nova" in html and "fita nova" in html)
    app2 = create_app(motors=MotorDriver(), state={"robot_id": 2})
    c2 = app2.test_client()
    c2.post("/login", data={"usuario": "operador", "senha": _SENHA})
    check("Robô sem Aurora: /api/fita_nova → 404", c2.get("/api/fita_nova").status_code == 404)


def test_pausa_do_aurora():
    section("PAUSA NA OTIMIZAÇÃO DO AURORA (12/11)")
    # Volta da P3, 12/11 17:45: no meio de um giro o Aurora mandou o status 3
    # (otimização do mapa concluída) e ficou 1 s sem pose nova; a missão
    # cancelou "pose velha (0.30 s)". Nos últimos 30 dias: 23 vezes, buracos
    # de 0,3 a 3,4 s; o status 3 chega até 0,6 s ANTES do buraco ou até 0,3 s
    # DEPOIS dele começar. Agora: para, espera a pose e replaneja.
    LONGE = [{"nome": "longe", "x": 6.0, "y": 3.5, "rumo": None}]

    def cenario(buraco_s, status_em, quando="reto", motivo="pose velha"):
        """status_em: segundos do status 3 relativos ao começo do buraco
        (negativo = antes; None = sem status 3)."""
        mis, robo, c, st, nav, tmp = montar_missao(x0=2.0, y0=3.5, rumo0=90.0, pois=LONGE)
        ev = {"t0": None, "status": False, "vmax_parado": 0.0, "pausou": False}

        def durante(t):
            m_ = mis.m
            fase = m_ and m_.get("fase")
            if ev["t0"] is None and m_ and (
                    (quando == "reto" and fase == "reto" and robo.x > 3.0)
                    or (quando == "giro" and fase == "girando" and abs(robo.w) > 0.2)):
                ev["t0"] = t
            if ev["t0"] is None:
                return
            dt_ = t - ev["t0"]
            if status_em is not None and not ev["status"] and dt_ >= status_em:
                mis.pose.otimizacoes += 1
                ev["status"] = True
            robo.pose_ok = not (0.0 <= dt_ < buraco_s)
            robo.pose_motivo = (f"pose velha ({max(0.31, dt_):.2f} s)" if motivo == "pose velha"
                                else "instável (salto recente)")
            if m_ and m_.get("pausa_aurora"):
                ev["pausou"] = True
                # 0,8 s depois do buraco começar, o robô já está parado
                if 0.8 <= dt_ < buraco_s:
                    ev["vmax_parado"] = max(ev["vmax_parado"], abs(robo.v), abs(robo.w) * 0.2)
        if status_em is not None and status_em < 0:
            # o status 3 chega ANTES do buraco: entrega já no gatilho
            pass
        ir(mis, "longe")
        rodar(mis, robo, c, 120, durante)
        return mis, ev

    m1, e1 = cenario(2.0, 0.0)
    check("Aurora: status 3 e 2 s sem pose no meio do reto → para, espera, replaneja e chega",
          m1.resultado and m1.resultado["ok"] and e1["pausou"] and e1["vmax_parado"] < 0.02,
          f"parado a {e1['vmax_parado'] * 100:.1f} cm/s · {m1.resultado and m1.resultado['texto']}")
    m2, e2 = cenario(3.4, 0.3, quando="giro")
    check("Aurora: no giro, 3,4 s sem pose e o status 3 chegando 0,3 s depois → espera e chega",
          m2.resultado and m2.resultado["ok"] and e2["pausou"],
          m2.resultado and m2.resultado["texto"])
    m3, e3 = cenario(2.0, None)
    check("Aurora: pose velha SEM status 3 → cancela como antes (perdeu a localização)",
          m3.resultado and not m3.resultado["ok"] and "perdeu a localização" in m3.resultado["texto"],
          m3.resultado and m3.resultado["texto"])
    m4, e4 = cenario(9.0, 0.0)
    check(f"Aurora: status 3 mas a pose não volta em {S.MISSAO_PAUSA_AURORA_MAX_S:g} s → cancela",
          m4.resultado and not m4.resultado["ok"] and "perdeu a localização" in m4.resultado["texto"],
          m4.resultado and m4.resultado["texto"])
    m5, e5 = cenario(0.5, None)
    check("Aurora: buraco curto (0,5 s) sem status 3 → cancela como antes",
          m5.resultado and not m5.resultado["ok"], m5.resultado and m5.resultado["texto"])
    # 12/11, 19:18:47: no ponto antes da porta a pose SALTOU 26 cm (a
    # otimização corrigindo) e o status 3 chegou 0,2 s depois; cancelou
    # "instável (salto recente)". Agora a mesma pausa.
    m6, e6 = cenario(1.2, 0.2, motivo="salto")
    check("Aurora: salto da pose e o status 3 chegando 0,2 s depois → para, espera e chega",
          m6.resultado and m6.resultado["ok"] and e6["pausou"] and e6["vmax_parado"] < 0.02,
          f"parado a {e6['vmax_parado'] * 100:.1f} cm/s · {m6.resultado and m6.resultado['texto']}")
    m7, e7 = cenario(1.2, None, motivo="salto")
    check("Aurora: salto da pose SEM status 3 → cancela como antes",
          m7.resultado and not m7.resultado["ok"] and "perdeu a localização" in m7.resultado["texto"],
          m7.resultado and m7.resultado["texto"])


def test_pausa_no_obstaculo():
    section("PAUSA NO OBSTÁCULO — para, espera, fala e retoma (13/11)")
    # Contrato da V1, item 3 (02/10), desenho fechado com o professor em 13/11:
    # obstáculo dentro da distância do bumper da fase → PARA (não cancela);
    # caminho livre por MISSAO_ESPERA_LIVRE_S seguidos → replaneja e segue;
    # falas que mudam com o tempo; depois de MISSAO_ESPERA_AVISO_S avisa o
    # operador e continua esperando, sem limite. O resto cancela como antes.
    LONGE = [{"nome": "longe", "x": 6.0, "y": 3.5, "rumo": None},
             {"nome": "lado", "x": 2.0, "y": 5.3, "rumo": None}]
    LIVRE = S.MISSAO_ESPERA_LIVRE_S

    def cenario(bloqueios, poi="longe", quando="reto", dist=0.30, limite=200.0, extra=None):
        """bloqueios: [(começo, fim)] em segundos desde o gatilho."""
        mis, robo, c, st, nav, tmp = montar_missao(x0=2.0, y0=3.5, rumo0=0.0, pois=LONGE)
        ev = {"t0": None, "vmax": 0.0, "falas": [], "fid": 0,
              "aviso": None, "fase_painel": None, "ativa_no_fim_do_bloqueio": None}
        fim_ult = max(b for _, b in bloqueios)

        def durante(t):
            m_ = mis.m
            fase = m_ and m_.get("fase")
            if ev["t0"] is None and m_ and (
                    (quando == "reto" and fase == "reto" and robo.x > 3.0)
                    or (quando == "giro" and fase == "girando" and abs(robo.w) > 0.2)):
                ev["t0"] = t
            if mis.fala and mis.fala["id"] != ev["fid"]:
                ev["fid"] = mis.fala["id"]
                ev["falas"].append((None if ev["t0"] is None else round(t - ev["t0"], 1),
                                    mis.fala["grupo"]))
            if ev["t0"] is None:
                return
            dt_ = t - ev["t0"]
            bloq = any(a <= dt_ < b for a, b in bloqueios)
            robo.perto_m = dist if bloq else None
            # 1,5 s depois de bloquear, até o caminho ficar livre pelo tempo
            # pedido, o robô tem de estar PARADO
            if bloqueios[0][0] + 1.5 <= dt_ < fim_ult + LIVRE - 0.1 and mis.ativa:
                ev["vmax"] = max(ev["vmax"], abs(robo.v), abs(robo.w) * 0.2)
                est = mis.estado()
                ev["fase_painel"] = est.get("fase")
                if (est.get("espera") or {}).get("aviso") and ev["aviso"] is None:
                    ev["aviso"] = dt_
            if abs(dt_ - (fim_ult - 0.1)) < 0.011:
                ev["ativa_no_fim_do_bloqueio"] = mis.ativa
            if extra:
                extra(dt_, mis, robo, st)
        ir(mis, poi)
        rodar(mis, robo, c, limite, durante)
        return mis, robo, ev

    m1, r1, e1 = cenario([(0.0, 5.0)])
    check("Obstáculo 5 s no meio do reto → para, espera, retoma e CHEGA",
          bool(m1.resultado) and m1.resultado["ok"] and e1["vmax"] < 0.02
          and math.hypot(r1.x - 6.0, r1.y - 3.5) < 0.15,
          f"parado a {e1['vmax'] * 100:.1f} cm/s · {m1.resultado and m1.resultado['texto']}")
    check(f"...e só volta a andar depois de {LIVRE:g} s de caminho livre; o painel diz 'esperando'",
          e1["vmax"] < 0.02 and e1["fase_painel"] == "esperando", f"painel: {e1['fase_painel']}")
    g1 = [g for _, g in e1["falas"]]
    check("...pede licença ao parar e agradece ao retomar",
          "licenca" in g1 and "espera_obrigado" in g1
          and g1.index("licenca") < g1.index("espera_obrigado"), str(e1["falas"]))
    check("...nunca passou do teto de força", r1.maior <= S.MISSAO_TETO_PCT + 1e-9,
          f"máx {r1.maior:.1f}%")

    m2, r2, e2 = cenario([(0.0, 4.0), (5.0, 9.0)])
    check("Livre só 1 s e alguém entra de novo → continua parado (os 2 s recomeçam)",
          bool(m2.resultado) and m2.resultado["ok"] and e2["vmax"] < 0.02,
          f"parado a {e2['vmax'] * 100:.1f} cm/s · {m2.resultado and m2.resultado['texto']}")

    m3, r3, e3 = cenario([(0.0, 6.0)], poi="lado", quando="giro", dist=0.15)
    check("Obstáculo a 15 cm durante o GIRO → para, espera e chega",
          bool(m3.resultado) and m3.resultado["ok"] and e3["vmax"] < 0.02,
          f"parado a {e3['vmax'] * 100:.1f} cm/s · {m3.resultado and m3.resultado['texto']}")

    m4, r4, e4 = cenario([(0.0, 150.0)], limite=400.0)
    check("Espera longa (150 s): NÃO cancela, nem por tempo esgotado, e chega depois",
          bool(e4["ativa_no_fim_do_bloqueio"]) and bool(m4.resultado) and m4.resultado["ok"],
          m4.resultado and m4.resultado["texto"])
    check(f"...avisa o operador aos {S.MISSAO_ESPERA_AVISO_S:g} s (painel e Torre)",
          e4["aviso"] is not None and abs(e4["aviso"] - S.MISSAO_ESPERA_AVISO_S) < 2.0,
          f"aviso aos {e4['aviso']} s")
    f4 = [(t, g) for t, g in e4["falas"] if t is not None and t >= 0]
    lic = [t for t, g in f4 if g == "licenca"]
    pas = [t for t, g in f4 if g == "espera_passar"]
    lon = [t for t, g in f4 if g == "espera_longa"]
    check("...as falas mudam com a espera: licença → 'posso passar?' (20 s) → fala calma (60 s)",
          bool(lic and pas and lon) and max(lic) < 20.5 and 19.5 <= min(pas) and max(pas) < 60.5
          and 59.5 <= min(lon), f"licença {lic} · passar {pas} · longa {lon}")
    check("...depois de 1 min fala só a cada 30 s (não vira ruído)",
          len(lon) >= 3 and all(b - a >= 29.0 for a, b in zip(lon, lon[1:])), str(lon))

    def parar(em, acao):
        feito = {"v": False}

        def extra(dt_, mis, robo, st):
            if dt_ >= em and not feito["v"]:
                feito["v"] = True
                acao(mis, robo, st)
        return extra
    m5, r5, e5 = cenario([(0.0, 60.0)], extra=parar(5.0, lambda m, r, s: m.cancelar("PARAR")))
    check("Esperando, PARAR → cancela", bool(m5.resultado) and not m5.resultado["ok"]
          and "PARAR" in m5.resultado["texto"], m5.resultado and m5.resultado["texto"])
    m6, r6, e6 = cenario([(0.0, 60.0)], extra=parar(5.0, lambda m, r, s: s.update(fleet_estop=True)))
    check("Esperando, E-Stop da Torre → cancela", bool(m6.resultado) and not m6.resultado["ok"]
          and "E-Stop" in m6.resultado["texto"], m6.resultado and m6.resultado["texto"])
    m7, r7, e7 = cenario([(0.0, 60.0)], extra=parar(5.0, lambda m, r, s: setattr(r, "lidar_ok", False)))
    check("Esperando, o C1 fica sem dado → cancela (fail-closed)",
          bool(m7.resultado) and not m7.resultado["ok"] and "C1" in m7.resultado["texto"],
          m7.resultado and m7.resultado["texto"])
    m8, r8, e8 = cenario([(0.0, 60.0)], extra=parar(5.0, lambda m, r, s: setattr(r, "pose_ok", False)))
    check("Esperando, perde a localização → cancela",
          bool(m8.resultado) and not m8.resultado["ok"] and "localização" in m8.resultado["texto"],
          m8.resultado and m8.resultado["texto"])
    m9, r9, e9 = cenario([(0.0, 60.0)], extra=parar(5.0, lambda m, r, s: s.update(
        battery={"missao_permitida": False, "nivel": "critica"})))
    check("Esperando, bateria sem permissão → cancela",
          bool(m9.resultado) and not m9.resultado["ok"] and "bateria" in m9.resultado["texto"],
          m9.resultado and m9.resultado["texto"])

    grupos = {g for _, g, _ in S.MISSAO_ESPERA_FALAS} | {"espera_obrigado"}
    check("Cada fala da espera tem frases no settings (5 ou mais jeitos)",
          all(len(S.VOZ_FRASES.get(g, [])) >= 5 for g in grupos),
          str({g: len(S.VOZ_FRASES.get(g, [])) for g in grupos}))


def test_faixa_e_zona_lenta():
    section("FAIXA DO CORPO E ZONA LENTA — quem entra pelo lado (13/11)")
    # Bancada da cena 1 (13/11, 16:51): o professor entrou pelo lado, perto, e
    # o robô pisou no pé dele. O leque de ±30° só cobre a largura do corpo a
    # partir de ~36 cm à frente, e do cruzeiro o robô rola 13–30 cm depois da
    # ordem de parar. Agora, no cruzeiro: a FAIXA da largura do corpo também
    # PARA; a faixa + margem, mais longe, só põe o robô DEVAGAR (sem parar —
    # pedido do professor: a sala e os eventos são apertados).
    from sensors.safety_bumper import SafetyBumper
    from slam.corpo import ROBO_MEIA_LARGURA_M as MEIA

    def ponto(frente, lado):
        return (15, math.degrees(math.atan2(lado, frente)) % 360, math.hypot(frente, lado) * 1000.0)
    b = SafetyBumper(fail_closed=False)
    b.feed_scan([ponto(0.30, 0.20), ponto(2.0, 0.0)])
    fx = b.frente_na_faixa(MEIA, 0.50)
    check("C1 de verdade: algo a 30 cm à frente e 20 cm de lado fica FORA do leque e DENTRO da faixa do corpo",
          not b.blocked_front and fx is not None and abs(fx - 0.30) < 0.01,
          f"leque bloqueado={b.blocked_front} · faixa={fx}")
    check("...e fora de uma faixa mais estreita que ele",
          b.frente_na_faixa(0.15, 0.50) is None)
    b.feed_scan([ponto(0.70, -0.35), ponto(0.30, 0.60)])
    check("...a 70 cm à frente e 35 cm de lado: fora do corpo, dentro da margem de 15 cm até 80 cm",
          b.frente_na_faixa(MEIA, 0.80) is None
          and abs((b.frente_na_faixa(MEIA + 0.15, 0.80) or 0) - 0.70) < 0.01
          and b.frente_na_faixa(MEIA + 0.15, 0.60) is None)
    b.feed_scan([ponto(0.30, 0.20)])
    b._last_scan_ts = None
    check("...sem dado fresco a faixa não responde (o fail-closed é dos vigias)",
          b.frente_na_faixa(MEIA, 0.50) is None)

    LONGE = [{"nome": "longe", "x": 6.0, "y": 3.5, "rumo": None}]
    V_CRUZ = RoboSim._v(S.MISSAO_RETO_PCT)
    V_LENTO = RoboSim._v(S.MISSAO_APROX_PCT)

    def cenario(pontos, de=0.0, ate=5.0, embalo=0.0, limite=200.0):
        mis, robo, c, st, nav, tmp = montar_missao(x0=2.0, y0=3.5, rumo0=0.0, pois=LONGE)
        if embalo:
            robo.tau_embalo = embalo
        ev = {"t0": None, "parou": False, "esperou": False, "v_dentro": [], "v_depois": [],
              "v_antes": 0.0}

        def durante(t):
            m_ = mis.m
            if ev["t0"] is None and m_ and m_.get("fase") == "reto" and robo.x > 3.0:
                ev["t0"] = t
                ev["v_antes"] = robo.v
            if ev["t0"] is None:
                return
            dt_ = t - ev["t0"]
            robo.frente = pontos if de <= dt_ < ate else None
            ev["esperou"] = ev["esperou"] or esperando(mis)
            if de + 2.0 <= dt_ < ate and mis.ativa and robo.x < 5.2:
                ev["v_dentro"].append(robo.v)
            if ate + 3.0 <= dt_ < ate + 4.0 and mis.ativa and robo.x < 5.2:
                ev["v_depois"].append(robo.v)
        ir(mis, "longe")
        rodar(mis, robo, c, limite, durante)
        return mis, robo, ev

    # 1) entra pelo lado, perto: dentro da faixa do corpo, fora do leque
    m1, r1, e1 = cenario([(0.30, 0.20)])
    check("Alguém entra pelo LADO a 30 cm (fora do leque) → o robô PARA e espera",
          e1["esperou"] and e1["v_dentro"] and max(e1["v_dentro"]) < 0.02,
          f"esperou={e1['esperou']} · v máx {max(e1['v_dentro'] or [9]) * 100:.1f} cm/s")
    check("...e, livre o caminho, retoma e CHEGA",
          bool(m1.resultado) and m1.resultado["ok"] and math.hypot(r1.x - 6.0, r1.y - 3.5) < 0.15,
          m1.resultado and m1.resultado["texto"])

    # 2) algo perto do caminho, mais longe: só devagar
    m2, r2, e2 = cenario([(0.65, 0.35)], ate=6.0)
    vd = e2["v_dentro"]
    check("Algo a 65 cm à frente e 35 cm de lado (fora do corpo, na margem) → NÃO para",
          not e2["esperou"] and vd and min(vd) > 0.03,
          f"esperou={e2['esperou']} · v mín {min(vd or [0]) * 100:.1f} cm/s")
    check(f"...mas anda DEVAGAR (força da chegada, ~{V_LENTO * 100:.0f} cm/s; o cruzeiro é ~{V_CRUZ * 100:.0f})",
          e2["v_antes"] > V_LENTO + 0.03 and vd and max(vd) <= V_LENTO + 0.02,
          f"antes {e2['v_antes'] * 100:.1f} · dentro até {max(vd or [9]) * 100:.1f} cm/s")
    check("...volta ao cruzeiro quando a zona fica livre, e chega",
          e2["v_depois"] and max(e2["v_depois"]) > V_LENTO + 0.03
          and bool(m2.resultado) and m2.resultado["ok"],
          f"depois {max(e2['v_depois'] or [0]) * 100:.1f} cm/s · {m2.resultado and m2.resultado['texto']}")

    # 3) com pouco atrito, só baixar a força não tira o embalo: freia ao entrar
    m3, r3, e3 = cenario([(0.65, 0.35)], ate=6.0, embalo=8.0)
    vd3 = e3["v_dentro"]
    check("Pouco atrito (embalo): entrando na zona lenta FREIA — 2 s depois já está devagar",
          not e3["esperou"] and vd3 and max(vd3) <= V_LENTO + 0.05,
          f"dentro até {max(vd3 or [9]) * 100:.1f} cm/s (cruzeiro {e3['v_antes'] * 100:.1f})")
    check("...e a chegada ainda freia depois (para no ponto)",
          bool(m3.resultado) and m3.resultado["ok"] and math.hypot(r3.x - 6.0, r3.y - 3.5) < 0.15,
          f"{m3.resultado and m3.resultado['texto']}")

    # 4) parede ao lado o caminho inteiro: nunca fica preso
    m4, r4, e4 = cenario([(0.10, 0.38), (0.40, 0.38), (0.70, 0.38)], ate=999.0)
    check("Parede a 38 cm de lado o trecho inteiro → vai devagar, NÃO para e CHEGA",
          not e4["esperou"] and bool(m4.resultado) and m4.resultado["ok"],
          f"esperou={e4['esperou']} · {m4.resultado and m4.resultado['texto']}")

    # 5) fora da margem: nada muda
    m5, r5, e5 = cenario([(0.65, 0.45), (0.90, 0.30)], ate=6.0)
    vd5 = e5["v_dentro"]
    check("Algo a 45 cm de lado, ou a 90 cm à frente (fora da zona) → segue no cruzeiro",
          not e5["esperou"] and vd5 and min(vd5) > V_LENTO + 0.03,
          f"v mín {min(vd5 or [0]) * 100:.1f} cm/s")
    check("...nunca passou do teto de força", max(r.maior for r in (r1, r2, r3, r4, r5))
          <= S.MISSAO_TETO_PCT + 1e-9)


def main():
    print(f"{BOLD}GATE DA FASE 4 — pose do Aurora (MOCK){RESET}")
    test_regras()
    test_aurora()
    test_sem_aurora()
    test_gravador()
    test_laser_aurora()
    test_silencio_da_pose()
    test_renovar_sessao()
    test_web()
    test_loop()
    test_bancada()
    test_config()
    test_nav()
    test_planejador()
    test_missao()
    test_chegada_base()
    test_malha_da_missao()
    test_pulsos_regulados()
    test_forca_fixa()
    test_vigia_do_giro()
    test_pausa_do_aurora()
    test_pausa_no_obstaculo()
    test_faixa_e_zona_lenta()
    test_braco()
    test_ambientes()
    test_mapeamento()
    test_mapa_c1()
    test_painel_mapeamento()
    test_rodas_paradas()
    test_fita_nova()
    ok = sum(1 for _, r, _ in _results if r)
    total = len(_results)
    print(f"\n{BOLD}RESULTADO: {ok}/{total}{RESET}",
          "VERDE ✅" if ok == total else "com falhas ❌")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
