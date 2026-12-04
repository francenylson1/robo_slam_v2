#!/usr/bin/env python3
"""
scripts/validate_phase1.py
Harness de validação do Gate da Fase 1 (Percepção) — Frota Mista v2.

Prova, em modo MOCK, os quatro critérios do Gate (+ blindagem da Fase 1.5):
  1. Leitura de tensão da bateria com precisão ±0.5V
  2. LIDAR (bumper) bloqueia a flag com objeto a 45cm
  3. BNO085 (heading) retorna Yaw estável sem drift (lógica/normalização)
  4. Loop 50Hz sem jitter acima de 5ms (medido com time.perf_counter())
  5. Fase 1.5 — bumper FAIL-CLOSED: sem varredura fresca → bloqueado
  6. Fase 1.5 — WATCHDOG: loop alimenta; travamento seria detectado
  7. Fase 4 — GRAVADOR DE VARREDURAS: nunca atrasa nem derruba o bumper
  8. BNO085 — reset automático pelo pino RST quando o sensor fica mudo
  9. JOYSTICK — some e volta (ou volta no modo errado) sem reiniciar o serviço

Uso (no PC de dev ou na Raspberry Pi via SSH):
    python3 scripts/validate_phase1.py

Saída: relatório verde/vermelho por item. Exit code 0 (tudo PASS) / 1 (qualquer FAIL).

NOTA: este script prova a LÓGICA e a MATEMÁTICA em MOCK. A confirmação FÍSICA
(multímetro, objeto real a 45cm, BNO085 sem drift por alguns minutos) é um
checklist de hardware separado, descrito no README.
"""

import os
import sys

# Garante saída UTF-8 mesmo em consoles legados (Windows cp1252).
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# Força MOCK ANTES de importar config.settings (decide MOCK_MODE no import).
os.environ["FROTA_MOCK"] = "1"

# Permite rodar a partir da raiz do projeto ou de dentro de scripts/.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from sensors.battery_monitor import BatteryMonitor
from sensors.safety_bumper   import SafetyBumper
from sensors.heading_lock    import HeadingLock
from sensors.scan_recorder   import ScanRecorder
from core.control_loop       import run_control_loop
from core.watchdog           import HardwareWatchdog
from config.settings import (
    OBSTACLE_STOP_DISTANCE_M, BATTERY_MIN_V, BATTERY_MAX_V,
    LIDAR_FRESH_TIMEOUT_S,
)

# ─────────────────────────────────────────────
# Util de relatório
# ─────────────────────────────────────────────
# Cores ANSI só quando a saída é um terminal compatível (evita lixo no console
# legado do Windows e em pipes/arquivos).
_USE_COLOR = sys.stdout.isatty() and os.name != "nt"
GREEN = "\033[92m" if _USE_COLOR else ""
RED   = "\033[91m" if _USE_COLOR else ""
BOLD  = "\033[1m"  if _USE_COLOR else ""
RESET = "\033[0m"  if _USE_COLOR else ""

_results = []   # (nome, ok, detalhe)


def check(name: str, ok: bool, detail: str = ""):
    _results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FALHA{RESET}"
    line = f"  [{tag}] {name}"
    if detail:
        line += f"  — {detail}"
    print(line)


def section(title: str):
    print(f"\n{BOLD}{title}{RESET}")


# ─────────────────────────────────────────────
# 0. REGRA DE SEGURANÇA Nº 0 — o teto de 15%
#
# Esta seção existe porque a regra mais importante do projeto não tinha
# NENHUMA verificação automatizada (descoberto em 22/09/2026, a pedido do
# professor). Um refactor poderia afrouxar o teto em silêncio e os três
# gates continuariam verdes.
#
# Roda ANTES de tudo, e num harness que já é regressão obrigatória — assim a
# regra não depende de alguém lembrar de rodar um script extra.
# ─────────────────────────────────────────────
def test_regra_zero():
    section("0. REGRA Nº 0 — teto de 15% e Emergency Stop em ≥20%")
    from core.motor_driver import MotorDriver
    from config.settings import MOTOR_MAX_POWER_PCT, MOTOR_EMERGENCY_STOP_PCT

    # 0a. os valores SÃO a regra: mudou o número, falhou o gate
    check("Teto de potência = 15% (MOTOR_MAX_POWER_PCT)",
          MOTOR_MAX_POWER_PCT == 15.0, f"{MOTOR_MAX_POWER_PCT}%")
    check("Emergency Stop em ≥20% (MOTOR_EMERGENCY_STOP_PCT)",
          MOTOR_EMERGENCY_STOP_PCT == 20.0, f"{MOTOR_EMERGENCY_STOP_PCT}%")
    check("O teto é menor que o gatilho de emergência",
          MOTOR_MAX_POWER_PCT < MOTOR_EMERGENCY_STOP_PCT)

    # 0a-bis. o PID não pode PASSAR do teto — se passar, ele mesmo dispara a
    #         emergência e trava o robô na operação normal (bloqueador achado
    #         em 22/09/2026, antes do primeiro movimento da Fase 3)
    from config.settings import PID_OUTPUT_MIN, PID_OUTPUT_MAX
    check("O PID satura NO teto, não acima dele",
          PID_OUTPUT_MAX <= MOTOR_MAX_POWER_PCT
          and PID_OUTPUT_MIN >= -MOTOR_MAX_POWER_PCT,
          f"PID em [{PID_OUTPUT_MIN}, {PID_OUTPUT_MAX}]")
    check("O PID nunca alcança o gatilho de emergência sozinho",
          PID_OUTPUT_MAX < MOTOR_EMERGENCY_STOP_PCT)

    # 0b. o clipping, no ponto único onde a regra vive
    m = MotorDriver()
    check("Abaixo do teto passa intacto (10% → 10%)",
          m._apply_safety_clip(10.0) == 10.0)
    check("Acima do teto é cortado, não recusado (16% → 15%)",
          m._apply_safety_clip(16.0) == MOTOR_MAX_POWER_PCT)
    check("Ré obedece ao mesmo teto (-16% → -15%)",
          m._apply_safety_clip(-16.0) == -MOTOR_MAX_POWER_PCT)
    check("Exatamente no teto é permitido (15% → 15%)",
          m._apply_safety_clip(15.0) == MOTOR_MAX_POWER_PCT)

    # 0c. o Emergency Stop — as linhas CRITICAL no log abaixo são ESPERADAS
    m2 = MotorDriver()
    saida = m2._apply_safety_clip(20.0)
    check("20% aciona Emergency Stop e devolve potência ZERO",
          saida == 0.0 and m2._emergency is True, f"devolveu {saida}")
    check("Depois do Emergency Stop, novo comando é IGNORADO",
          (m2.set_speed(10.0, 10.0) or True) and m2._emergency is True)

    # 0d. pela API pública, que é por onde o robô é comandado de verdade
    m3 = MotorDriver()
    m3.set_speed(80.0, 80.0)
    check("set_speed(80%, 80%) não move o robô — dispara a Regra 0",
          m3._emergency is True)

    m4 = MotorDriver()
    m4.set_speed(12.0, -12.0)
    check("Operação normal (12%) NÃO dispara emergência",
          m4._emergency is False)

    # 0e. o operador não consegue furar o teto nem com o manche no fim
    fonte_joy = open(os.path.join(_ROOT, "core", "joystick_reader.py"),
                     encoding="utf-8").read()
    check("O joystick ESCALA pelo teto (manche cheio = 15%, não 100%)",
          "* MOTOR_MAX_POWER_PCT" in fonte_joy)
    check("O joystick ainda aplica clamp explícito depois da escala",
          "min(MOTOR_MAX_POWER_PCT" in fonte_joy)

    # 0e-bis. RETENÇÃO AO PARAR (Fase 3) — o "freio" é um enable INVERTIDO.
    #         Provado fisicamente em 22/09/2026 empurrando o robô: nível BAIXO
    #         segura, nível ALTO solta. O código fazia o contrário ao parar, e
    #         o robô ficava livre toda vez que parava.
    from config.settings import (BRAKE_HOLD_S, BRAKE_LEVEL_FREE,
                                 BRAKE_LEVEL_HOLD)
    check("Segurar e soltar são níveis OPOSTOS",
          BRAKE_LEVEL_HOLD != BRAKE_LEVEL_FREE,
          f"segura={BRAKE_LEVEL_HOLD} solta={BRAKE_LEVEL_FREE}")
    check("Segurar é o nível BAIXO (driver ligado) — medido no robô",
          BRAKE_LEVEL_HOLD == 0)

    m5 = MotorDriver()
    check("O robô NASCE segurando, com a soltura já agendada — senão ficaria "
          "retido para sempre depois do boot",
          m5._timer_ret is not None)
    m5.set_speed(10.0, 10.0)
    check("Mover marca o robô como NÃO parado", m5._stopped is False)
    m5.stop()
    check("Parar marca o robô como parado e agenda a soltura",
          m5._stopped is True)
    # O loop de 50 Hz chama stop() a cada ciclo: se cada chamada reagendasse o
    # temporizador, a retenção nunca soltaria. Só a TRANSIÇÃO agenda.
    antes = m5._timer_ret
    m5.stop(); m5.stop()
    check("stop() repetido NÃO reagenda a soltura (o loop chama a 50 Hz)",
          m5._timer_ret is antes)
    m5.set_speed(10.0, 10.0)
    check("Voltar a mover CANCELA a soltura agendada",
          m5._timer_ret is None)
    m5.stop()

    check("Há tempo de retenção configurado (0 = segurar sempre, p/ rampa)",
          BRAKE_HOLD_S >= 0, f"{BRAKE_HOLD_S}s")

    # 0e-ter. O PONTO DE ENTRADA também precisa ser verificado.
    #
    # Em 22/09/2026 o main.py foi para produção com um NameError —
    # MOTOR_MAX_POWER_PCT usado sem estar importado — e os QUATRO harnesses
    # passaram verdes, porque nenhum deles importa o main.py: eles testam os
    # módulos, não o ponto de entrada. O serviço subiu quebrado no robô.
    #
    # Esta verificação estática pega a classe inteira do erro: toda constante do
    # settings usada no main.py tem que estar importada lá.
    import ast as _ast
    import config.settings as _cfg

    _fonte = open(os.path.join(_ROOT, "main.py"), encoding="utf-8").read()
    _arvore = _ast.parse(_fonte)

    _importados = set()
    for _no in _ast.walk(_arvore):
        if isinstance(_no, _ast.ImportFrom) and _no.module == "config.settings":
            _importados.update(a.asname or a.name for a in _no.names)

    _do_settings = {n for n in dir(_cfg) if n.isupper()}
    _usados = {n.id for n in _ast.walk(_arvore)
               if isinstance(n, _ast.Name) and n.id in _do_settings}
    _faltando = sorted(_usados - _importados)

    check("Toda constante do settings usada no main.py está IMPORTADA lá",
          not _faltando,
          ("faltam: " + ", ".join(_faltando)) if _faltando else "")

    # 0f. ninguém pode desviar do ponto único de controle
    #     (é assim que um bypass futuro é pego: escrevendo direto no PWM/GPIO)
    infratores = []
    for pasta, _, arquivos in os.walk(_ROOT):
        if "old_versions" in pasta or "__pycache__" in pasta or ".git" in pasta:
            continue
        for nome in arquivos:
            if not nome.endswith(".py"):
                continue
            caminho = os.path.join(pasta, nome)
            if os.path.normpath(caminho).endswith(
                    os.path.join("core", "motor_driver.py")):
                continue        # o dono legítimo do hardware
            if os.path.abspath(caminho) == os.path.abspath(__file__):
                continue        # este arquivo cita os nomes para procurá-los
            try:
                texto = open(caminho, encoding="utf-8").read()
            except Exception:
                continue
            if os.path.normpath(caminho).endswith(
                    os.path.join("sensors", "bno_reset.py")):
                continue        # exceção única, conferida linha a linha abaixo
            # "GPIO.OUT" fecha a brecha de um setup(..., GPIO.OUT, initial=...)
            # que escreveria no pino sem nunca chamar GPIO.output (23/09/2026).
            if any(m in texto for m in ("ChangeDutyCycle", "GPIO.output",
                                        "GPIO.OUT", "GPIO.PWM")):
                infratores.append(os.path.relpath(caminho, _ROOT))

    check("Só o motor_driver.py toca em PWM/GPIO — ninguém contorna a Regra 0",
          not infratores,
          ("contornando: " + ", ".join(infratores)) if infratores else "")

    # 0f-bis. QUEM PODE MANDAR VELOCIDADE (Fase 4, decisão de 29/09/2026).
    #   "Nenhum caminho de rede move o robô" tinha UMA exceção decidida em
    #   23/09: a missão "vá até o POI X". Aqui ela vira teste. Só podem chamar
    #   set_speed / set_target_speed_tps: o joystick (main.py), a malha de
    #   rumo (core/control_loop.py), a MISSÃO (slam/missao.py) e as
    #   ferramentas de bancada/validação. Qualquer arquivo de rede (web/,
    #   fleet/, tower/) ou qualquer outro novo que chame → vermelho.
    permitidos = {os.path.join("core", "motor_driver.py"), "main.py",
                  os.path.join("core", "control_loop.py"),
                  os.path.join("slam", "missao.py")}
    chamadores, de_rede = [], []
    for pasta, _, arquivos in os.walk(_ROOT):
        if any(x in pasta for x in ("old_versions", "__pycache__", ".git", ".venv")):
            continue
        for nome in arquivos:
            if not nome.endswith((".py", ".html", ".js")):
                continue
            caminho = os.path.join(pasta, nome)
            rel = os.path.relpath(caminho, _ROOT)
            try:
                texto = open(caminho, encoding="utf-8").read()
            except Exception:
                continue
            if nome.endswith(".py"):
                # Só CHAMADAS de verdade contam (comentário e docstring, não):
                # lê a árvore do código.
                try:
                    arv = _ast.parse(texto)
                except SyntaxError:
                    chamadores.append(rel + " (não compila)")
                    continue
                chama = any(isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                            and n.func.attr in ("set_speed", "set_target_speed_tps")
                            for n in _ast.walk(arv))
            else:
                chama = "set_speed" in texto or "set_target_speed_tps" in texto
            if not chama:
                continue
            if rel.split(os.sep)[0] in ("web", "fleet", "tower"):
                de_rede.append(rel)
                continue
            if rel in permitidos:
                continue
            if rel.startswith(os.path.join("scripts", "bancada_")) or \
               rel.startswith(os.path.join("scripts", "validate_")):
                continue            # ferramentas de bancada e os próprios harnesses
            chamadores.append(rel)
    check("Nenhum arquivo de rede (web/, fleet/, tower/) manda velocidade",
          not de_rede, ("mandando: " + ", ".join(de_rede)) if de_rede else "")
    check("Só joystick, malha de rumo, MISSÃO e bancada chamam set_speed",
          not chamadores, ("fora da lista: " + ", ".join(chamadores)) if chamadores else "")
    # A missão respeita o próprio teto (12%) além do teto de 15% do driver.
    from config import settings as _st2
    check("O teto da missão fica abaixo do teto da Regra Nº 0",
          _st2.MISSAO_TETO_PCT < MOTOR_MAX_POWER_PCT,
          f"{_st2.MISSAO_TETO_PCT}% < {MOTOR_MAX_POWER_PCT}%")

    # 0g. A exceção única: os pinos do BNO085 (sensors/bno_reset.py) — o RST
    #     e, desde 24/09/2026, o interruptor de energia (BC327). Só esses dois
    #     pinos, toda saída nasce em BAIXO, todo pino solto fica com pull-up,
    #     nunca output/PWM/nível alto, e nenhum dos dois pode ser de motor,
    #     encoder, UART nem I2C.
    import re
    from config import settings as _st
    txt = open(os.path.join(_ROOT, "sensors", "bno_reset.py"), encoding="utf-8").read()
    codigo = "\n".join(l.split("#")[0] for l in txt.splitlines())
    setups = re.findall(r"GPIO\.setup\(([^)]*)\)", codigo)
    so_os_pinos = bool(setups) and all(
        a.strip().startswith(("BNO_RESET_PIN,", "BNO_POWER_PIN,")) for a in setups)
    saidas = [a for a in setups if "GPIO.OUT" in a]
    so_baixo = bool(saidas) and all("initial=GPIO.LOW" in a for a in saidas)
    soltos_pu = all("GPIO.PUD_UP" in a for a in setups if "GPIO.IN" in a)
    proibido = [m for m in ("GPIO.output", "GPIO.PWM", "ChangeDutyCycle", "HIGH")
                if m in codigo]
    check("Pinos do BNO: só RST e energia, só em nível BAIXO, sem output/PWM",
          so_os_pinos and so_baixo and soltos_pu and not proibido,
          f"setups={len(setups)}, saídas={len(saidas)}"
          + (f", proibido: {proibido}" if proibido else ""))
    ocupados = {_st.PIN_DIR_E, _st.PIN_BREAK_E, _st.PIN_PWM_E, _st.PIN_HALL_E,
                _st.PIN_DIR_D, _st.PIN_BREAK_D, _st.PIN_PWM_D, _st.PIN_HALL_D,
                2, 3, 14, 15}
    motor = [_st.PIN_DIR_E, _st.PIN_BREAK_E, _st.PIN_PWM_E, _st.PIN_HALL_E,
             _st.PIN_DIR_D, _st.PIN_BREAK_D, _st.PIN_PWM_D, _st.PIN_HALL_D]
    check("Pinos dos motores: 8 diferentes, fora de I2C, UART e pinos do BNO",
          len(set(motor)) == 8
          and not set(motor) & {2, 3, 14, 15, _st.BNO_RESET_PIN, _st.BNO_POWER_PIN},
          f"direção esquerda = GPIO {_st.PIN_DIR_E}")
    check("Pino do reset não é de motor, encoder, I2C nem UART",
          _st.BNO_RESET_PIN not in ocupados, f"GPIO {_st.BNO_RESET_PIN}")
    pp = _st.BNO_POWER_PIN
    check("Pino da energia do BNO: livre, diferente do RST e nasce com pull-up (GPIO 0–8)",
          pp is None or (pp not in ocupados and pp != _st.BNO_RESET_PIN and 0 <= pp <= 8),
          f"GPIO {pp}")


# ─────────────────────────────────────────────
# 1. BATERIA — precisão ±0.5V
# ─────────────────────────────────────────────
def test_battery():
    section("1. Bateria — precisão ±0.5V (round-trip Vbat→Vout→Vbat)")
    bat = BatteryMonitor()
    last_percent = None
    monotonic_ok = True
    for vbat in [42.0, 40.0, 38.0, 36.0, 33.0, 30.0]:
        bat.set_mock_voltage(vbat)
        status = bat.read_once()
        measured = status["voltage_v"]
        err = abs(measured - vbat)
        check(f"Vbat={vbat:.1f}V → leitura {measured:.2f}V (erro {err:.3f}V ≤ 0.5)",
              err <= 0.5)
        # percent deve cair monotonicamente conforme a tensão cai
        if last_percent is not None and status["percent"] > last_percent + 1e-6:
            monotonic_ok = False
        last_percent = status["percent"]
        if not (0.0 <= status["percent"] <= 100.0):
            monotonic_ok = False
    check(f"Percentual monotônico e dentro de [0,100] "
          f"(faixa {BATTERY_MIN_V:.0f}–{BATTERY_MAX_V:.0f}V)", monotonic_ok)


# ─────────────────────────────────────────────
# 1b. BATERIA — níveis e permissão de missão (24/09/2026)
# A Fase 4 só roda autônomo com a bateria medida. Aqui se prova a lógica com
# um relógio controlado: confirmação, histerese, leitura absurda e leitura velha.
# ─────────────────────────────────────────────
def test_battery_alarme():
    """Alarme de bateria (04/12/2026): níveis novos, curva de descarga em CSV,
    falas e o desligar da Pi — tudo com relógio de mentira, sem desligar nada."""
    import tempfile
    from config.settings import (BATTERY_SHUTDOWN_V, BATTERY_LOW_V, BATTERY_CRITICAL_V,
                                 BATTERY_CONFIRM_READS, BATTERY_HYSTERESIS_V,
                                 BATTERY_SHUTDOWN_WAIT_S, BATTERY_LOG_S,
                                 BATTERY_READ_INTERVAL_S, VOZ_COOLDOWN_S)
    from core.alarme_bateria import AlarmeBateria
    from core.voz_servico import VozServico
    section("1c. Alarme de bateria — fala sem a tela, recusa, desliga a Pi, curva")

    check("Limites aprovados em 04/12: 36,0 / 34,5 / 33,0 V",
          (BATTERY_LOW_V, BATTERY_CRITICAL_V, BATTERY_SHUTDOWN_V) == (36.0, 34.5, 33.0))
    check("Mudar de nível exige ~1 min (a arrancada não dispara o alarme)",
          BATTERY_CONFIRM_READS * BATTERY_READ_INTERVAL_S >= 60.0,
          f"{BATTERY_CONFIRM_READS} × {BATTERY_READ_INTERVAL_S:g} s")

    n = BATTERY_CONFIRM_READS
    t = [5000.0]
    falas, desligou = [], []
    pasta = tempfile.mkdtemp(prefix="bat_")
    bat = BatteryMonitor(pasta_log=pasta)
    al = AlarmeBateria(bat, falas.append, lambda: desligou.append(t[0]),
                       clock=lambda: t[0])

    def ler(v, k=1):
        bat.set_mock_voltage(v)
        for _ in range(k):
            t[0] += BATTERY_READ_INTERVAL_S
            bat.read_once(agora=t[0])
            al.passo(t[0])
        return bat.nivel(t[0])

    # Boot com uma leitura ruim de 32 V (como o 36,5 V do robô 1 em 04/12):
    # não pode desligar a Pi nem falar "vou desligar".
    ler(32.0)
    check("Boot com 1 leitura abaixo de 33 V → NÃO vai direto para 'desligar'",
          bat.nivel(t[0]) == "desconhecida" and not falas and not desligou,
          bat.nivel(t[0]))
    check("Boot normal (38 V) → ok, calado", ler(38.0) == "ok" and not falas)

    ler(35.5, n)
    check("Entrou na 'baixa' → fala 'bateria' na hora, pelo serviço",
          bat.nivel(t[0]) == "baixa" and falas == ["bateria"], str(falas))
    ler(35.5, int(VOZ_COOLDOWN_S["bateria"] / BATTERY_READ_INTERVAL_S) - 2)
    check("Na 'baixa' não repete antes do silêncio de 3 min", falas == ["bateria"], str(falas))
    ler(35.5, 3)
    check("Depois de 3 min repete a fala", falas == ["bateria", "bateria"], str(falas))

    ler(34.0, n)
    check("Entrou na 'critica' → fala 'bateria_critica'",
          bat.nivel(t[0]) == "critica" and falas[-1] == "bateria_critica", str(falas))

    ler(32.5, n)
    check("Entrou em 'desligar' → fala 'bateria_desligar' uma vez, ainda NÃO desliga",
          bat.nivel(t[0]) == "desligar" and falas[-1] == "bateria_desligar"
          and falas.count("bateria_desligar") == 1 and not desligou, str(falas))
    t_ent = t[0]
    ler(32.5, int(BATTERY_SHUTDOWN_WAIT_S / BATTERY_READ_INTERVAL_S) - 1)
    check(f"Antes de {BATTERY_SHUTDOWN_WAIT_S:g} s não desliga", not desligou)
    ler(32.5, 2)
    check(f"Depois de {BATTERY_SHUTDOWN_WAIT_S:g} s desliga a Pi UMA vez",
          len(desligou) == 1 and desligou[0] - t_ent >= BATTERY_SHUTDOWN_WAIT_S,
          str(desligou))
    ler(32.5, 20)
    check("Não manda desligar de novo", len(desligou) == 1)

    # Carregador ligado a tempo: desiste de desligar.
    t2 = [9000.0]
    f2, d2 = [], []
    b2 = BatteryMonitor()
    a2 = AlarmeBateria(b2, f2.append, lambda: d2.append(1), clock=lambda: t2[0])

    def ler2(v, k=1):
        b2.set_mock_voltage(v)
        for _ in range(k):
            t2[0] += BATTERY_READ_INTERVAL_S
            b2.read_once(agora=t2[0])
            a2.passo(t2[0])
    ler2(38.0); ler2(32.5, n)
    ler2(BATTERY_SHUTDOWN_V + BATTERY_HYSTERESIS_V + 1.0, n)
    ler2(BATTERY_SHUTDOWN_V + BATTERY_HYSTERESIS_V + 1.0,
         int(BATTERY_SHUTDOWN_WAIT_S / BATTERY_READ_INTERVAL_S) + 2)
    check("Carregador ligado antes do prazo (tensão sobe) → NÃO desliga",
          not d2 and b2.nivel(t2[0]) != "desligar", b2.nivel(t2[0]))

    # Curva de descarga: uma linha por minuto no CSV do dia.
    arqs = sorted(os.listdir(pasta))
    linhas = open(os.path.join(pasta, arqs[0]), encoding="utf-8").read().splitlines() if arqs else []
    check("Grava a curva de descarga em data/bateria/AAAA-MM-DD.csv",
          len(arqs) == 1 and arqs[0].endswith(".csv")
          and linhas and linhas[0] == "hora,v_media,v_min,v_max,leituras,nivel",
          str(arqs))
    seg = t[0] - 5000.0
    esperado = int(seg // BATTERY_LOG_S)
    check("Uma linha por minuto, com média/mín/máx e o nível",
          abs((len(linhas) - 1) - esperado) <= 1
          and all(len(l.split(",")) == 6 for l in linhas[1:]),
          f"{len(linhas) - 1} linhas para {seg:.0f} s")
    check("Sem pasta (padrão) não grava nada", BatteryMonitor().pasta_log is None)

    # Voz pelo serviço: sorteia sem repetir a última e acha os .wav do rosto.
    tocou = []
    import random
    voz = VozServico(tocar_fn=tocou.append, sorteio=random.Random(1))
    seq = [voz.falar("bateria") for _ in range(6)]
    check("A voz do serviço acha os .wav da 'bateria' e não repete a última",
          all(seq) and all(a != b for a, b in zip(seq, seq[1:])) and len(tocou) == 6,
          str(seq))
    check("Existem os .wav das falas novas (bateria_critica, bateria_desligar)",
          bool(voz.arquivos("bateria_critica")) and bool(voz.arquivos("bateria_desligar")))
    check("Fala sem arquivo não derruba nada (devolve None)",
          voz.falar("nao_existe") is None)


def test_battery_levels():
    import sensors.battery_monitor as bm_mod
    from config.settings import (BATTERY_LOW_V, BATTERY_CRITICAL_V,
                                 BATTERY_HYSTERESIS_V, BATTERY_CONFIRM_READS,
                                 BATTERY_STALE_S, BATTERY_R1_OHM, BATTERY_R2_OHM)
    section("1b. Bateria — níveis (ok/baixa/critica/desconhecida) e missão")
    bat = BatteryMonitor()
    t = [1000.0]

    def ler(v, n=1):
        bat.set_mock_voltage(v)
        for _ in range(n):
            t[0] += 5.0
            bat.read_once(agora=t[0])
        return bat.nivel(t[0])

    n = BATTERY_CONFIRM_READS
    check("Sem leitura nenhuma → desconhecida, missão NEGADA",
          bat.nivel(t[0]) == "desconhecida" and bat.missao_permitida(t[0]) is False)
    check("Primeira leitura 38 V → ok, missão permitida",
          ler(38.0) == "ok" and bat.missao_permitida(t[0]) is True)

    abaixo = BATTERY_LOW_V - 0.2
    check(f"Uma leitura a {abaixo:.1f} V (tensão cedendo sob carga) → segue ok",
          ler(abaixo) == "ok")
    ler(38.0)
    check(f"{n} leituras seguidas a {abaixo:.1f} V → baixa: recusa missão NOVA, "
          f"a que anda continua (04/12)",
          ler(abaixo, n) == "baixa" and bat.missao_permitida(t[0]) is False
          and bat.missao_continua(t[0]) is True
          and bat.get_status(t[0])["missao_continua"] is True)
    quase = BATTERY_LOW_V + BATTERY_HYSTERESIS_V - 0.2
    check(f"Histerese: {quase:.1f} V não devolve a ok",
          ler(quase, n + 2) == "baixa")
    volta = BATTERY_LOW_V + BATTERY_HYSTERESIS_V + 0.1
    check(f"{volta:.1f} V por {n} leituras → ok", ler(volta, n) == "ok")

    crit = BATTERY_CRITICAL_V - 0.5
    check(f"{crit:.1f} V por {n} leituras → critica, missão NEGADA e a que anda cancela",
          ler(crit, n) == "critica" and bat.missao_permitida(t[0]) is False
          and bat.missao_continua(t[0]) is False
          and bat.get_status(t[0])["missao_permitida"] is False)
    quase_c = BATTERY_CRITICAL_V + BATTERY_HYSTERESIS_V - 0.2
    check(f"Histerese: {quase_c:.1f} V segue critica", ler(quase_c, n + 2) == "critica")

    v_antes, niv_antes, err_antes = bat.voltage_v, bat.nivel(t[0]), bat._err_streak
    ler(0.0, 2)
    check("A0 solto (~0 V) → leitura descartada: não vira critica nem muda a tensão",
          bat.voltage_v == v_antes and bat.nivel(t[0]) == niv_antes
          and bat._err_streak == err_antes + 2)
    velho = bat._last_ok_ts + BATTERY_STALE_S + 1.0
    check(f"Sem leitura boa por mais de {BATTERY_STALE_S:g} s → desconhecida, missão NEGADA",
          bat.nivel(velho) == "desconhecida" and bat.missao_permitida(velho) is False)
    check("Leitura boa depois de desconhecida → nível volta na hora",
          ler(38.0) == "ok")

    fator_orig = bm_mod.BATTERY_CAL_FACTOR
    try:
        bm_mod.BATTERY_CAL_FACTOR = 1.05
        b2 = BatteryMonitor()
        ida_volta = b2._vout_to_vbat(b2._vbat_to_vout(37.0))
        sem_fator = 2.0 * (BATTERY_R1_OHM + BATTERY_R2_OHM) / BATTERY_R2_OHM
        escala = b2._vout_to_vbat(2.0) / sem_fator
    finally:
        bm_mod.BATTERY_CAL_FACTOR = fator_orig
    check("Fator de calibração multiplica a tensão lida (1,05 → +5%)",
          abs(ida_volta - 37.0) < 1e-9 and abs(escala - 1.05) < 1e-9,
          f"escala {escala:.4f}")

    # O fator é de CADA robô (17/11/2026): vem de /etc/frota.conf.
    import subprocess
    _cod = ("import os; os.environ['FROTA_MOCK']='1'; "
            "os.environ['FROTA_BATTERY_CAL_FACTOR']='1.105'; "
            "from config import settings as s; print(s.BATTERY_CAL_FACTOR)")
    _out = subprocess.run([sys.executable, "-c", _cod], capture_output=True, text=True,
                          cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    _linha = (_out.stdout.strip().splitlines() or [""])[-1]
    check("FROTA_BATTERY_CAL_FACTOR no /etc/frota.conf troca o fator do robô",
          _linha == "1.105", _linha or _out.stderr[-200:])


# ─────────────────────────────────────────────
# 2. BUMPER — bloqueio a 45cm
# ─────────────────────────────────────────────
def test_bumper():
    section(f"2. Bumper — bloqueio frontal (limite {OBSTACLE_STOP_DISTANCE_M*100:.0f}cm)")
    bmp = SafetyBumper()

    blocked = bmp.set_mock_obstacle(0.45, angle_deg=0.0)
    check("Objeto a 45cm à frente (0°) → blocked_front = True", blocked is True)

    free = bmp.set_mock_obstacle(0.60, angle_deg=0.0)
    check("Objeto a 60cm à frente (0°) → blocked_front = False", free is False)

    side = bmp.set_mock_obstacle(0.45, angle_deg=90.0)
    check("Objeto a 45cm na lateral (90°, fora do arco ±30°) → False", side is False)

    edge = bmp.set_mock_obstacle(0.45, angle_deg=330.0)
    check("Objeto a 45cm em 330° (dentro do arco) → True", edge is True)


# ─────────────────────────────────────────────
# 3. HEADING — Yaw estável + normalização do erro
# ─────────────────────────────────────────────
def test_heading():
    section("3. Heading — Yaw estável (sem drift) e normalização ±180°")
    hl = HeadingLock()

    # Trava em 90° e alimenta amostras com ruído limitado (±0.3°), drift zero.
    hl.set_mock_yaw(90.0)
    hl.read_once()
    hl.lock_heading()
    hl.mock_noise_deg = 0.3

    max_err = 0.0
    errs = []
    for _ in range(300):                 # ~300 amostras
        hl.read_once()
        e = hl.get_yaw_error()
        errs.append(e)
        max_err = max(max_err, abs(e))
    mean_err = sum(errs) / len(errs)
    check(f"Erro máximo ≤ 1.0° sob ruído ±0.3° (máx {max_err:.3f}°)", max_err <= 1.0)
    check(f"Sem drift sistemático: |média do erro| ≤ 0.2° (média {mean_err:.3f}°)",
          abs(mean_err) <= 0.2)

    # Wrap-around: travar em 179° e ler -179° → erro pequeno (~2°), não ~358°.
    hl.mock_noise_deg = 0.0
    hl.set_mock_yaw(179.0)
    hl.read_once()
    hl.lock_heading()
    hl.set_mock_yaw(-179.0)
    hl.read_once()
    wrap_err = hl.get_yaw_error()
    check(f"Wrap ±180°: travado 179°, lido -179° → erro {wrap_err:.1f}° (|erro| ≤ 5)",
          abs(wrap_err) <= 5.0)

    # Parser UART-RVC (quadro sintético) — o BNO085 migrou de I2C para
    # UART-RVC por causa do bug de clock stretching da Pi.
    import struct
    body = bytes([0xAA, 0xAA, 0x00]) + struct.pack(
        "<6h", 12345, -500, 30, 0, 0, 981) + b"\x00\x00\x00"
    good = body + bytes([sum(body[2:]) & 0xFF])
    yaw = HeadingLock.parse_rvc_frame(good)
    check(f"RVC: quadro válido → yaw {yaw}° (esperado 123.45°)", yaw == 123.45)
    bad_sum = good[:-1] + bytes([(good[-1] + 1) & 0xFF])
    check("RVC: checksum corrompido → rejeitado (None)",
          HeadingLock.parse_rvc_frame(bad_sum) is None)
    bad_hdr = b"\xAB" + good[1:]
    check("RVC: header inválido → rejeitado (None)",
          HeadingLock.parse_rvc_frame(bad_hdr) is None)
    check("RVC: tamanho errado → rejeitado (None)",
          HeadingLock.parse_rvc_frame(good[:-2]) is None)


# ─────────────────────────────────────────────
# 5. BUMPER FAIL-CLOSED (Fase 1.5)
# ─────────────────────────────────────────────
def test_bumper_fail_closed():
    import time
    section(f"5. Bumper FAIL-CLOSED (Fase 1.5) — dado velho (> "
            f"{LIDAR_FRESH_TIMEOUT_S*1000:.0f}ms) → bloqueado")
    bmp = SafetyBumper(fail_closed=True)

    check("Sem nenhuma varredura desde o boot → blocked_front = True",
          bmp.blocked_front is True)
    check("healthy = False sem varredura", bmp.healthy is False)

    free = bmp.set_mock_obstacle(2.0, angle_deg=0.0)
    check("Varredura fresca com caminho livre (2m) → blocked_front = False",
          free is False and bmp.blocked_front is False)
    check("healthy = True com dado fresco", bmp.healthy is True)

    # Simula LIDAR mudo: simplesmente deixa o dado envelhecer além do timeout
    time.sleep(LIDAR_FRESH_TIMEOUT_S + 0.1)
    check(f"LIDAR mudo por {LIDAR_FRESH_TIMEOUT_S + 0.1:.1f}s → blocked_front = True "
          "(fail-closed)", bmp.blocked_front is True)
    check("healthy = False com dado velho", bmp.healthy is False)

    blocked_again = bmp.set_mock_obstacle(2.0, angle_deg=0.0)
    check("LIDAR volta a alimentar (caminho livre) → libera sozinho (False)",
          blocked_again is False and bmp.blocked_front is False)

    hb = bmp.health()
    # Contrato EXATO de health(). Comparação por igualdade, não por "contém":
    # se um campo for acrescentado ou removido, este teste precisa falhar e
    # obrigar a decisão a ser consciente. Os dois últimos entraram na Fase 2
    # para o rosto animado olhar na direção do obstáculo.
    check("health() expõe o contrato completo para a telemetria e para o rosto",
          set(hb) == {"healthy", "fail_closed", "last_scan_age_s",
                      "nearest_deg", "nearest_m"},
          ", ".join(sorted(hb)))

    dev = SafetyBumper()   # MOCK puro: fail-closed automático fica inativo
    check("MOCK puro (fail_closed auto-inativo) → False sem varredura "
          "(dev não trava)", dev.blocked_front is False)

    # Porta do C1 do bumper (21/10/2026): com dois C1 no robô, ttyUSB0 pode ser
    # o de cima depois de um reboot — o bumper ficaria cego a 22 cm.
    ep = SafetyBumper.escolher_porta
    serie = "/dev/serial/by-id/usb-Silicon_Labs_CP2102N_X-if00-port0"
    check("Porta por série configurada → usa ela, mesmo com dois C1",
          ep(serie, ["/dev/ttyUSB0", "/dev/ttyUSB1"]) == serie)
    check("Dois C1 e nada configurado → recusa (None, fail-closed)",
          ep("", ["/dev/ttyUSB0", "/dev/ttyUSB1"]) is None)
    check("Um C1 e nada configurado → o único presente",
          ep("", ["/dev/ttyUSB1"]) == "/dev/ttyUSB1")


# ─────────────────────────────────────────────
# 5b. LEITOR DO C1 EM BLOCO (26/10/2026)
# ─────────────────────────────────────────────
def test_leitor_c1():
    """P5 cancelada 'algo à frente (bumper)': a iter_scans da rplidar morria em
    'New scan flags mismatch' quando a porta perdia bytes. O LeitorC1 realinha
    e nunca entrega meia volta ao bumper."""
    section("5b. Leitor do C1 em bloco — bytes perdidos não derrubam o bumper")
    import random
    from sensors.safety_bumper import LeitorC1

    def pacote(novo, ang, d):
        a, dd = int(ang * 64), int(d * 4)
        return bytes([(15 << 2) | ((0 if novo else 1) << 1) | (1 if novo else 0),
                      ((a & 0x7f) << 1) | 1, (a >> 7) & 0xff, dd & 0xff, dd >> 8])
    s, ref = b"", []
    for v in range(6):
        sc = []
        for i in range(400):
            ang, d = i * 0.9, 500 + 3 * i + v
            s += pacote(i == 0, ang, d)
            sc.append((15, int(ang * 64) / 64, d))
        ref.append(sc)
    r, got, rng, i = LeitorC1(), [], random.Random(1), 0
    while i < len(s):
        k = rng.randint(1, 700)
        got += r.alimentar(s[i:i + k])
        i += k
    check("Fluxo limpo em pedaços quaisquer → as voltas iguais às da rplidar",
          got == ref[:5] and r.realinhamentos == 0, f"{len(got)} voltas")
    corte = 5 * 400 * 2 + 1003                  # 7 bytes somem no meio da 3ª volta
    r = LeitorC1()
    got = r.alimentar(bytes([0x13, 0x99]) + s[:corte] + s[corte + 7:])
    check("Bytes perdidos → realinha sem exceção; a volta estragada é descartada inteira",
          got == [ref[0], ref[1], ref[3], ref[4]] and r.realinhamentos == 1,
          f"{len(got)} voltas, {r.realinhamentos} realinhamentos")
    r = LeitorC1()
    check("Começo no meio de uma volta → a meia volta não vira varredura",
          r.alimentar(s[777:]) == ref[1:5])
    r = LeitorC1()
    r.alimentar(s[:3000]); r.descartar()
    check("Fila velha descartada → só volta inteira depois", r.alimentar(s[3000:]) == ref[2:5])
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "sensors", "c1_topo.py"), encoding="utf-8").read()
    check("Bumper e C1 de cima leem pelo LeitorC1 (varreduras), não pela iter_scans",
          "iter_scans(" not in src and "varreduras(LIDAR_BUF_MAX_BYTES)" in src
          and "iter_scans(" not in open(sys.modules["sensors.safety_bumper"].__file__,
                                       encoding="utf-8").read().split("class SafetyBumper")[1])


# ─────────────────────────────────────────────
# 6. WATCHDOG (Fase 1.5)
# ─────────────────────────────────────────────
def test_watchdog():
    import time
    section("6. Watchdog (Fase 1.5) — alimentação e detecção de travamento")
    wd = HardwareWatchdog(timeout_s=0.3, pet_interval_s=0.05)

    check("Desarmado: não 'dispararia'", wd.would_have_fired is False)
    wd.arm()
    check("Armado em modo MOCK no PC (sem /dev/watchdog)",
          wd.mode == "mock" and wd.armed is True)
    wd.pet(force=True)
    check("Alimentado → não dispararia", wd.would_have_fired is False)

    # Simula loop travado: ninguém alimenta por mais que o timeout
    time.sleep(0.4)
    check("Loop 'travado' por 0.4s (> 0.3s) → dispararia "
          "(na Pi: systemd reinicia o serviço / HW reinicia a placa)",
          wd.would_have_fired is True)

    wd.pet(force=True)
    check("Loop voltou a alimentar → não dispararia", wd.would_have_fired is False)

    wd.disarm()
    check("Desarmado no shutdown gracioso → não dispararia (sem reboot)",
          wd.armed is False and wd.would_have_fired is False)

    hb = wd.health()
    check("health() expõe mode/armed/last_pet_age_s para a telemetria",
          set(hb) == {"mode", "armed", "last_pet_age_s"})


# ─────────────────────────────────────────────
# 4. LOOP 50Hz — jitter < 5ms
# ─────────────────────────────────────────────
class _NullMotors:
    def stop(self):
        pass


def test_loop():
    section("4. Loop 50Hz — jitter abaixo de 5ms (5s de execução)")
    state = {
        "running": True, "mode": "JOYSTICK",
        "blocked": False, "yaw_error": 0.0,
        "battery": {"voltage_v": 0.0, "percent": 0.0},
        "loop": {},
    }
    bat = BatteryMonitor()
    bmp = SafetyBumper()
    hl  = HeadingLock()
    wd  = HardwareWatchdog()
    wd.arm()

    lp = run_control_loop(
        state,
        motors=_NullMotors(), bumper=bmp, heading=hl, battery=bat,
        joystick=None, watchdog=wd, duration_s=5.0,
    )
    check("Watchdog alimentado pelo loop 50Hz (sem disparo em 5s)",
          wd.would_have_fired is False and
          state.get("watchdog", {}).get("armed") is True)
    wd.disarm()
    print(f"     medido: {lp['hz']:.1f}Hz | jitter avg {lp['jitter_ms_avg']:.3f}ms "
          f"| max {lp['jitter_ms_max']:.3f}ms | atrasados {lp['late_pct']:.2f}% "
          f"({lp['late_count']}/{lp['cycles']})")

    # Critérios válidos em qualquer SO: a média deve ficar muito abaixo de 5ms e a
    # frequência próxima de 50Hz.
    check(f"Jitter médio {lp['jitter_ms_avg']:.3f}ms < 5.0ms", lp["jitter_ms_avg"] < 5.0)
    check(f"Frequência ≈ 50Hz (medido {lp['hz']:.1f}Hz, tolerância ±2Hz)",
          abs(lp["hz"] - 50.0) <= 2.0)

    # Jitter por-ciclo (Gate: "sem jitter acima de 5ms"): só é uma garantia REAL na
    # plataforma-alvo (Pi/Linux headless dedicada). Num PC multitarefa o escalonador
    # preempta a thread e gera picos que NÃO vêm do nosso código — lá o resultado é
    # apenas informativo.
    _on_target = sys.platform.startswith("linux")
    if _on_target:
        check(f"≥99% dos ciclos dentro de 5ms (atrasados {lp['late_pct']:.2f}%)",
              lp["late_pct"] < 1.0)
        check(f"Jitter máximo {lp['jitter_ms_max']:.3f}ms < 5.0ms",
              lp["jitter_ms_max"] < 5.0)
    else:
        print(f"     [INFO] jitter por-ciclo (max {lp['jitter_ms_max']:.1f}ms, "
              f"atrasados {lp['late_pct']:.2f}%) é informativo neste SO "
              f"(multitarefa) — o veredito do Gate deve ser obtido NA PI.")


# ─────────────────────────────────────────────
# 7. GRAVADOR DE VARREDURAS (Fase 4)
# O gravador vive na thread do bumper (a porta do C1 só tem um leitor). A regra
# dele é nunca atrasar nem derrubar a segurança — é isso que esta seção prova.
# ─────────────────────────────────────────────
def test_scan_recorder():
    import json
    import tempfile
    import time
    section("7. Gravador de varreduras (Fase 4) — nunca afeta o bumper")

    scan = [(15, 0.0, 450.0), (15, 90.0, 1200.0), (15, 180.5, 0.0)]
    with tempfile.TemporaryDirectory() as tmp:
        # (a) O bumper decide igual com e sem gravador.
        bmp = SafetyBumper()
        rec = ScanRecorder(tmp, period_s=0.0, yaw_fn=lambda: 12.345,
                           moving_fn=lambda: False)
        bmp.recorder = rec
        check("Com gravador, obstáculo a 45cm à frente → blocked_front = True",
              bmp.feed_scan(scan) is True)

        # (b) Um gravador que LANÇA não derruba o bumper.
        class Quebrado:
            def offer(self, _):
                raise RuntimeError("disco pegou fogo")
        bmp2 = SafetyBumper()
        bmp2.recorder = Quebrado()
        try:
            r = bmp2.feed_scan(scan)
            ok = r is True
        except Exception:
            ok = False
        check("Gravador que lança exceção → bumper segue bloqueando, sem erro", ok)

        # (c) Fila cheia (disco parado): offer não bloqueia, descarta e conta.
        cheio = ScanRecorder(tmp, period_s=0.0, queue_size=4)
        t0 = time.perf_counter()
        for _ in range(200):
            cheio.offer(scan)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        check("200 ofertas com a fila cheia não bloqueiam (< 50 ms no total)",
              dt_ms < 50.0 and cheio.kept == 4 and cheio.dropped == 196,
              f"{dt_ms:.1f} ms, aceitas {cheio.kept}, descartadas {cheio.dropped}")

        # (d) O período limita a taxa: 10 ofertas seguidas a 1 s → 1 aceita.
        lento = ScanRecorder(tmp, period_s=1.0)
        n = sum(1 for _ in range(10) if lento.offer(scan))
        check("Período de 1 s: 10 varreduras seguidas → só 1 gravada", n == 1,
              f"aceitas {n}")

        # (e) Ida e volta pelo disco: formato, distância zero descartada.
        rec.write_record(rec._q.get_nowait())
        rec._close()
        arqs = [os.path.join(r, f) for r, _, fs in os.walk(tmp) for f in fs]
        reg = json.loads(open(arqs[0], encoding="utf-8").readline())
        check("Registro gravado: ângulos em centigraus, mm, yaw, mov; zero fora",
              reg["p"] == [[0, 450], [9000, 1200]] and reg["yaw"] == 12.35
              and reg["mov"] is False and len(arqs) == 1,
              f"{reg['p']} yaw={reg['yaw']}")

        # (f) Erro de E/S é contado, não propagado.
        ruim = ScanRecorder(os.path.join(arqs[0], "nao-e-pasta"), period_s=0.0)
        try:
            ruim.write_record({"t": time.time(), "yaw": None, "mov": False, "p": []})
            ok = ruim.health()["io_errors"] == 1
        except Exception:
            ok = False
        check("Falha de escrita no disco → contada em io_errors, sem exceção", ok)

    # (g) O teto apaga as horas mais antigas primeiro.
    with tempfile.TemporaryDirectory() as tmp:
        for h in ("2026-09-20/10", "2026-09-21/10", "2026-09-22/10"):
            os.makedirs(os.path.join(tmp, os.path.dirname(h)), exist_ok=True)
            with open(os.path.join(tmp, h + ".jsonl"), "w") as f:
                f.write("x" * 600_000)
        cap = ScanRecorder(tmp, max_total_mb=1.0)
        cap._enforce_cap()
        sobrou = sorted(os.path.relpath(os.path.join(r, f), tmp).replace(os.sep, "/")
                        for r, _, fs in os.walk(tmp) for f in fs)
        check("Teto de 1 MB com 3 horas de 0,6 MB → sobra só a mais recente",
              sobrou == ["2026-09-22/10.jsonl"], ", ".join(sobrou))


# ─────────────────────────────────────────────
# 7b. C1 DE CIMA (21/10/2026, decisões E1–E5)
# Leitor próprio, fora da segurança: tubo e < 15 cm descartados, uma volta
# entregue uma vez só, volta velha não grava, e nunca abre a porta do bumper.
# ─────────────────────────────────────────────
def test_c1_topo():
    import json
    import tempfile
    from sensors.c1_topo import C1Topo, filtrar, mesma_porta
    section("7b. C1 de cima (1,43 m) — leitor separado do bumper")

    volta = [(15, 0.0, 110.0), (15, 352.0, 2500.0), (15, 18.0, 3000.0),
             (15, 90.0, 120.0), (15, 90.5, 2900.0), (15, 270.0, 3100.0)]
    check("Filtro: tubo (348°–20°, atravessa o 0°) e < 15 cm fora",
          filtrar(volta) == [[9050, 2900], [27000, 3100]], str(filtrar(volta)))

    topo = C1Topo(porta="/dev/x", porta_bumper="/dev/y", max_idade_s=0.5)
    topo.receber(volta, agora=100.0)
    v1 = topo.volta_nova(agora=100.2)
    v2 = topo.volta_nova(agora=100.3)
    check("Volta nova entregue uma vez só (a 2ª pergunta → None)",
          v1 is not None and v1["idade_s"] == 0.2 and v2 is None)
    topo.receber(volta, agora=200.0)
    check("Volta mais velha que 0,5 s não vai ao gravador",
          topo.volta_nova(agora=200.8) is None)

    check("Mesma porta (o bumper) é reconhecida; portas vazias não",
          mesma_porta("/dev/ttyUSB0", "/dev/ttyUSB0")
          and not mesma_porta("", "") and not mesma_porta("/dev/ttyUSB0", "/dev/ttyUSB1"))
    recusa = C1Topo(porta="/dev/ttyUSB0", porta_bumper="/dev/ttyUSB0")
    recusa.start()
    check("Configurado com a porta do bumper → recusa, nenhuma thread",
          recusa._thread is None and not recusa.ligado)
    desl = C1Topo(porta="", porta_bumper="/dev/ttyUSB0")
    desl.start()
    check("Sem FROTA_LIDAR_TOPO_PORT → desligado, nenhuma thread",
          desl._thread is None and not desl.ligado)

    scan = [(15, 0.0, 450.0), (15, 90.0, 1200.0)]
    with tempfile.TemporaryDirectory() as tmp:
        topo2 = C1Topo(porta="/dev/x", porta_bumper="/dev/y")
        topo2.receber(volta)
        rec = ScanRecorder(tmp, period_s=0.0, topo_fn=topo2.volta_nova)
        bmp = SafetyBumper()
        bmp.recorder = rec
        bmp.feed_scan(scan)
        reg = rec._q.get_nowait()
        check("Gravador põe a volta de cima na mesma linha (\"c143\")",
              reg.get("c143", {}).get("p") == [[9050, 2900], [27000, 3100]]
              and reg["p"] == [[0, 450], [9000, 1200]])

        def quebra():
            raise RuntimeError("C1 de cima sumiu")
        rec2 = ScanRecorder(tmp, period_s=0.0, topo_fn=quebra)
        bmp2 = SafetyBumper()
        bmp2.recorder = rec2
        try:
            ok = bmp2.feed_scan(scan) is True and "c143" not in rec2._q.get_nowait()
        except Exception:
            ok = False
        check("C1 de cima que lança → bumper bloqueia igual, linha gravada sem c143", ok)
        json.dumps(reg)   # o registro continua serializável


# ─────────────────────────────────────────────
# 8. BNO085 — RESET AUTOMÁTICO (23/09/2026)
# O sensor às vezes acorda mudo; o pino RST o reinicia. Aqui se prova a lógica
# com um reset falso e um relógio controlado: quando reseta, quando espera,
# e que o yaw travado é esquecido (o sensor zera o yaw ao reiniciar).
# ─────────────────────────────────────────────
def test_bno_reset():
    from config.settings import BNO_MUTE_RESET_S, BNO_RESET_BACKOFF_S
    section("8. BNO085 — reset automático quando fica mudo")
    pulsos = []
    hl = HeadingLock(reset_fn=lambda: pulsos.append(1) or True)
    t0 = 1000.0
    hl._start_ts = t0
    hl._last_frame_ts = t0

    check(f"Mudo há menos de {BNO_MUTE_RESET_S:g} s → não reseta",
          hl._vigiar_mudo(t0 + BNO_MUTE_RESET_S - 0.1) is False and not pulsos)

    hl.locked_yaw = 42.0
    r1 = hl._vigiar_mudo(t0 + BNO_MUTE_RESET_S + 0.1)
    check(f"Mudo há {BNO_MUTE_RESET_S:g} s → um pulso no RST",
          r1 is True and len(pulsos) == 1)
    check("Depois do reset o yaw travado é esquecido (a referência mudou)",
          hl.locked_yaw is None)

    t1 = t0 + BNO_MUTE_RESET_S + 0.1
    cedo = hl._vigiar_mudo(t1 + BNO_RESET_BACKOFF_S[0] - 0.1)
    tarde = hl._vigiar_mudo(t1 + BNO_RESET_BACKOFF_S[0] + 0.1)
    check(f"Continua mudo: espera {BNO_RESET_BACKOFF_S[0]:g} s antes do 2º reset (sem rajada)",
          cedo is False and tarde is True and len(pulsos) == 2)

    hl._last_frame_ts = t1 + 20.0
    hl._registrar_volta()
    check("Quadro voltou → contador zera, total preservado",
          hl._resets_seguidos == 0 and hl.resets_total == 2)
    check("Com quadros chegando, não reseta",
          hl._vigiar_mudo(t1 + 20.5) is False and len(pulsos) == 2)

    hl2 = HeadingLock(reset_fn=lambda: False)
    hl2._reset_ok = False
    hl2._start_ts = t0
    check("Sem pino RST configurado → só avisa, nunca tenta pulsar",
          hl2._vigiar_mudo(t0 + 60) is False and hl2.resets_total == 0
          and hl2._mudo_avisado is True)

    # Interruptor de energia (24/09/2026): RST na 1ª tentativa, corte total
    # a partir da BNO_POWER_CYCLE_FROM-ésima; corte que falha cai no RST.
    from config.settings import BNO_POWER_CYCLE_FROM
    acoes = []
    hl3 = HeadingLock(reset_fn=lambda: acoes.append("rst") or True,
                      power_on_fn=lambda: acoes.append("ligar") or True,
                      power_cycle_fn=lambda: acoes.append("ciclo") or True)
    hl3._start_ts = t0
    hl3._last_frame_ts = t0
    t = t0 + BNO_MUTE_RESET_S + 0.1
    for _ in range(3):
        hl3._vigiar_mudo(t)
        t += BNO_RESET_BACKOFF_S[-1] + 1.0
    esperado = ["rst" if k + 1 < BNO_POWER_CYCLE_FROM else "ciclo" for k in range(3)]
    check(f"Mudo seguido: RST primeiro, corte total a partir da {BNO_POWER_CYCLE_FROM}ª tentativa",
          acoes == esperado and hl3.ciclos_total == esperado.count("ciclo"),
          f"ações {acoes}")

    acoes.clear()
    hl4 = HeadingLock(reset_fn=lambda: acoes.append("rst") or True,
                      power_cycle_fn=lambda: acoes.append("ciclo") or False)
    hl4._start_ts = t0
    hl4._last_frame_ts = t0
    hl4._resets_seguidos = BNO_POWER_CYCLE_FROM - 1
    hl4._last_reset_ts = t0 - 1000.0
    hl4._vigiar_mudo(t0 + 100.0)
    check("Corte de energia que falha → cai de volta no RST",
          acoes == ["ciclo", "rst"] and hl4.ciclos_total == 0, f"ações {acoes}")

    acoes.clear()
    hl3._partida()
    check("Partida: liga a energia do BNO ANTES do reset de partida",
          acoes == ["ligar", "rst"], f"ações {acoes}")


# ─────────────────────────────────────────────
# 9. JOYSTICK — some e volta sem reiniciar o serviço (30/09/2026)
#
# Na bancada de 30/09 o receptor do PG-9076 caiu (sobrecorrente no USB) e
# voltou como "Nintendo Pro Controller". O leitor pegava o controle uma vez
# só: joystick mudo até reiniciar. Aqui um pygame de mentira faz o controle
# sumir, voltar no modo errado e voltar no certo.
# ─────────────────────────────────────────────
def test_joystick_reconexao():
    section("9. JOYSTICK — some e volta sem reiniciar o serviço")
    import threading as _th
    import time as _time
    import core.joystick_reader as jr
    from config.settings import (MOTOR_MAX_POWER_PCT, JOYSTICK_NOMES_ACEITOS,
                                 JOYSTICK_PROCURA_S)

    class Ev:
        def __init__(self, tipo, **kw):
            self.type = tipo
            self.__dict__.update(kw)

    class FakePg:
        JOYAXISMOTION, JOYBUTTONDOWN, JOYDEVICEADDED, JOYDEVICEREMOVED = 1, 2, 3, 4

        class error(Exception):
            pass

        def __init__(self):
            self.devs, self.fila, self.contagens = [], [], 0
            pg = self

            class _Evento:
                @staticmethod
                def get():
                    fila, pg.fila = pg.fila, []
                    return fila

            class _Joy:
                @staticmethod
                def get_count():
                    pg.contagens += 1
                    return len(pg.devs)

                @staticmethod
                def Joystick(i):
                    return pg.devs[i]

            self.event, self.joystick = _Evento, _Joy

    class FakeJs:
        def __init__(self, pg, nome, iid):
            self.pg, self.nome, self.iid = pg, nome, iid
            self.eixos, self.sumiu = [0.0, 0.0], False

        def get_name(self):         return self.nome
        def get_instance_id(self):  return self.iid
        def init(self):             pass
        def quit(self):             pass

        def get_axis(self, i):
            if self.sumiu:
                raise self.pg.error("Joystick not initialized")
            return self.eixos[i]

    aceito  = JOYSTICK_NOMES_ACEITOS[0]
    nintendo = "Nintendo Co., Ltd. Pro Controller"
    original = getattr(jr, "pygame", None)
    pg = FakePg()
    jr.pygame = pg
    try:
        moves, botoes = [], []
        r = jr.JoystickReader(move_callback=lambda e, d: moves.append((e, d)),
                              button_callback=botoes.append)

        pg.devs = [FakeJs(pg, aceito, 0)]
        r._passo(agora=0.0)
        h = r.health()
        check("Acha o controle aceito e conecta", h["conectado"] and h["nome"] == aceito,
              f"{h}")

        pg.devs[0].eixos = [0.0, -1.0]           # manche todo para a frente
        pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=0)]
        r._passo(agora=0.1)
        check("Manche para a frente comanda os motores (no teto)",
              moves[-1:] == [(MOTOR_MAX_POWER_PCT, MOTOR_MAX_POWER_PCT)], f"{moves[-1:]}")

        # Teto do GIRO por robô (17/11/2026, robô 2 a 10%): frente não muda.
        giro_orig = jr.JOYSTICK_GIRO_MAX_PCT
        try:
            jr.JOYSTICK_GIRO_MAX_PCT = 10.0
            pg.devs[0].eixos = [1.0, 0.0]        # manche todo para a direita
            pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=0)]
            r._passo(agora=0.2)
            giro = moves[-1]
            pg.devs[0].eixos = [0.0, -1.0]       # todo para a frente de novo
            pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=0)]
            r._passo(agora=0.3)
            frente = moves[-1]
        finally:
            jr.JOYSTICK_GIRO_MAX_PCT = giro_orig
        check("Teto do giro a 10%: manche todo de lado → rodas a +10/−10 (não 15)",
              giro == (10.0, -10.0), f"{giro}")
        check("Teto do giro não mexe na frente: manche à frente segue no teto",
              frente == (MOTOR_MAX_POWER_PCT, MOTOR_MAX_POWER_PCT), f"{frente}")
        check("Sem FROTA_JOY_GIRO_PCT o giro usa o teto geral (robô 1 sem mudança)",
              os.environ.get("FROTA_JOY_GIRO_PCT") or giro_orig == MOTOR_MAX_POWER_PCT,
              f"{giro_orig}")

        # ── sumiu do USB ────────────────────────────────────────────────
        pg.devs = []
        pg.fila = [Ev(pg.JOYDEVICEREMOVED, instance_id=0)]
        r._passo(agora=1.0)
        h = r.health()
        check("Controle some → desconectado e contado como perda",
              not h["conectado"] and h["perdas"] == 1, f"{h}")
        check("Controle some → manda MANCHE SOLTO (0, 0), o último comando não fica valendo",
              moves[-1] == (0.0, 0.0), f"{moves[-1]}")

        n = pg.contagens
        r._passo(agora=1.0 + JOYSTICK_PROCURA_S / 2)
        check("Sem controle, procura no ritmo combinado (não a cada ciclo)",
              pg.contagens == n, f"{pg.contagens - n} procura(s) extra")

        # ── voltou no modo errado (o que aconteceu em 30/09) ─────────────
        errado = FakeJs(pg, nintendo, 1)
        errado.eixos = [0.0, -1.0]
        pg.devs = [errado]
        pg.fila = [Ev(pg.JOYDEVICEADDED, device_index=0)]
        r._passo(agora=2.0)
        h = r.health()
        check("Volta como 'Nintendo Pro Controller' → RECUSADO, com o motivo",
              not h["conectado"] and h["recusado"] == nintendo
              and "não conferido" in h["motivo"], f"{h}")
        n_moves, n_bot = len(moves), len(botoes)
        pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=1),
                   Ev(pg.JOYBUTTONDOWN, instance_id=1, button=0)]
        r._passo(agora=2.1)
        check("Controle recusado NÃO move o robô nem aperta botão",
              len(moves) == n_moves and len(botoes) == n_bot)

        # ── voltou no modo certo ────────────────────────────────────────
        pg.devs = [FakeJs(pg, aceito, 2)]
        pg.fila = [Ev(pg.JOYDEVICEADDED, device_index=0)]
        r._passo(agora=3.0)
        h = r.health()
        check("Volta como o controle aceito → reconecta sozinho",
              h["conectado"] and h["reconexoes"] == 1 and h["recusado"] is None, f"{h}")
        pg.devs[0].eixos = [1.0, 0.0]            # manche para a direita
        pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=2)]
        r._passo(agora=3.1)
        check("Depois de reconectar, o manche volta a comandar",
              moves[-1] == (MOTOR_MAX_POWER_PCT, -MOTOR_MAX_POWER_PCT), f"{moves[-1]}")

        # ── some no meio de uma leitura ─────────────────────────────────
        pg.devs[0].sumiu = True
        pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=2)]
        r._passo(agora=3.2)
        h = r.health()
        check("Erro de leitura do eixo → perda + manche solto (não trava)",
              not h["conectado"] and h["perdas"] == 2 and moves[-1] == (0.0, 0.0), f"{h}")

        # ── a thread não morre com erro ─────────────────────────────────
        def _explode():
            raise RuntimeError("falha de teste")
        pg.event.get = staticmethod(_explode)
        r2 = jr.JoystickReader()
        r2._running = True
        t = _th.Thread(target=r2._monitor_loop, daemon=True)
        t.start()
        _time.sleep(0.1)
        vivo = t.is_alive()
        r2._running = False
        t.join(timeout=JOYSTICK_PROCURA_S + 1.0)
        check("Erro no loop NÃO mata a thread do joystick", vivo)

        # ── comando velho (30/09): o filtro ADIA, nunca descarta ─────────
        def _fila():
            fila, pg.fila = pg.fila, []
            return fila
        pg.event.get = staticmethod(_fila)
        pg.devs = [FakeJs(pg, aceito, 5)]
        moves.clear()
        r3 = jr.JoystickReader(move_callback=lambda e, d: moves.append((e, d)))
        r3._passo(agora=10.0)
        pg.devs[0].eixos = [0.0, -1.0]
        pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=5)]
        r3._passo(agora=10.10)                      # frente cheio
        pg.devs[0].eixos = [0.0, 0.0]
        pg.fila = [Ev(pg.JOYAXISMOTION, instance_id=5)]
        r3._passo(agora=10.12)                      # soltou 20 ms depois
        r3._passo(agora=10.20)                      # sem evento novo
        check("Manche solto 20 ms depois do anterior: a volta ao centro NÃO se perde",
              moves[-1:] == [(0.0, 0.0)], f"comandos {moves}")

        # ── timeout NÃO é silêncio do manche ──────────────────────────────
        r3._passo(agora=20.0)
        check("Manche parado no fim do curso, sem evento há 10 s → NÃO é timeout",
              r3.timed_out(agora=20.1) is False)
        check("Leitor parado há mais que o limite → timeout",
              r3.timed_out(agora=21.0) is True)
        pg.devs = []
        pg.fila = [Ev(pg.JOYDEVICEREMOVED, instance_id=5)]
        r3._passo(agora=30.0)
        check("Sem controle no USB → timeout", r3.timed_out(agora=30.0) is True)

        # ── o loop apaga o comando: a malha de rumo não reenvia a reta ─────
        class _MotoresConta:
            def __init__(self):
                self.cmds, self.paradas = [], 0
            def set_speed(self, e, d, segurar_parada=False):
                self.cmds.append((e, d))
            def stop(self):
                self.paradas += 1

        class _MalhaReta:
            def corrigir(self, e, d, yaw, ok):
                return (e, d)                        # "reta": sempre reenvia
            def health(self):
                return {}

        class _JoyMorto:
            def timed_out(self):
                return True

        mot = _MotoresConta()
        st = {"running": True, "mode": "JOYSTICK", "blocked": False,
              "yaw_error": 0.0, "battery": {}, "loop": {},
              "cmd_motores": (12.0, 12.0)}           # comando velho de reta
        run_control_loop(st, motors=mot, bumper=SafetyBumper(),
                         heading=HeadingLock(), battery=BatteryMonitor(),
                         joystick=_JoyMorto(), assist=_MalhaReta(),
                         duration_s=0.3)
        check("Joystick não confiável → o loop apaga o comando e a malha NÃO reenvia a reta",
              st.get("cmd_motores") is None and mot.cmds == [] and mot.paradas > 0,
              f"reenvios {len(mot.cmds)}, paradas {mot.paradas}")
    finally:
        if original is not None:
            jr.pygame = original


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def main():
    print(f"{BOLD}═══ Validação do Gate da Fase 1 — Frota Mista v2 (MOCK) ═══{RESET}")
    test_regra_zero()
    test_battery()
    test_battery_levels()
    test_battery_alarme()
    test_bumper()
    test_heading()
    test_loop()
    test_bumper_fail_closed()
    test_leitor_c1()
    test_watchdog()
    test_scan_recorder()
    test_c1_topo()
    test_bno_reset()
    test_joystick_reconexao()

    total  = len(_results)
    passed = sum(1 for _, ok, _ in _results if ok)
    print(f"\n{BOLD}Resultado: {passed}/{total} verificações OK{RESET}")
    if passed == total:
        print(f"{GREEN}{BOLD}GATE DA FASE 1: VERDE ✅{RESET}")
        print("Lembrete: confirme as provas FÍSICAS na Pi (checklist do README).")
        return 0
    print(f"{RED}{BOLD}GATE DA FASE 1: VERMELHO ❌ — há verificações falhando.{RESET}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
