"""
core/alarme_bateria.py
Alarme de bateria (aprovado pelo professor em 04/12/2026).

Olha o NÍVEL do BatteryMonitor (que já confirma por 60 s e tem histerese) e:
  - "baixa":    fala "bateria" ao entrar e a cada VOZ_COOLDOWN_S["bateria"];
                a recusa de missão nova é do monitor (missao_permitida);
  - "critica":  fala "bateria_critica" ao entrar e a cada cooldown; o cancelar
                da missão é da própria missão (missao_continua = False);
  - "desligar": fala "bateria_desligar" UMA vez, espera BATTERY_SHUTDOWN_WAIT_S
                e desliga a Pi com segurança. Se a tensão voltar antes (alguém
                ligou o carregador), desiste e registra.

Por quê: em 02–03/12 a Pi do robô 2 caiu duas vezes com a bateria acabando, sem
aviso nenhum (a fala dependia da tela do rosto, que estava desligada), e a Pi
caía seca. Desligar antes do corte protege o cartão.

O relógio, a fala e o desligar são injetáveis: o harness testa tudo sem esperar
e sem desligar nada.
"""

import logging
import subprocess
import threading
import time

log = logging.getLogger(__name__)

from config.settings import (BATTERY_SHUTDOWN_WAIT_S, MOCK_MODE,
                             VOZ_COOLDOWN_PADRAO, VOZ_COOLDOWN_S)

FALA_DO_NIVEL = {"baixa": "bateria", "critica": "bateria_critica",
                 "desligar": "bateria_desligar"}


def desligar_pi():
    """Desliga a Pi pelo systemd (o serviço roda como o usuário do robô, com
    sudo sem senha nos dois robôs). Em MOCK nunca desliga."""
    if MOCK_MODE:
        log.warning("[Alarme] (MOCK) desligaria a Pi agora.")
        return
    log.critical("[Alarme] Bateria no fim — desligando a Pi (systemctl poweroff).")
    subprocess.run(["sync"], check=False)
    subprocess.run(["sudo", "-n", "systemctl", "poweroff"], check=False)


class AlarmeBateria:
    def __init__(self, battery, falar_fn, desligar_fn=desligar_pi,
                 clock=time.monotonic, intervalo_s: float = 1.0):
        self.battery = battery
        self._falar = falar_fn
        self._desligar = desligar_fn
        self._clock = clock
        self.intervalo_s = intervalo_s
        self._nivel = None
        self._ult_fala = None        # instante da última fala do nível atual
        self._desligar_em = None     # instante marcado para desligar
        self.desligou = False
        self._running = False
        self._thread = None

    def passo(self, agora: float | None = None) -> str:
        agora = self._clock() if agora is None else agora
        nivel = self.battery.nivel(agora)

        if nivel != self._nivel:
            if self._desligar_em is not None and nivel != "desligar":
                log.warning(f"[Alarme] Desligamento cancelado: bateria voltou a "
                            f"'{nivel}' (carregador?).")
                self._desligar_em = None
            if nivel in FALA_DO_NIVEL:
                log.warning(f"[Alarme] Bateria '{nivel}' "
                            f"({self.battery.voltage_v:.1f} V).")
            self._nivel = nivel
            self._ult_fala = None

        chave = FALA_DO_NIVEL.get(nivel)
        if chave is None:
            return nivel

        if nivel == "desligar":
            if self._desligar_em is None:
                self._falar(chave)
                self._desligar_em = agora + BATTERY_SHUTDOWN_WAIT_S
                log.critical(f"[Alarme] A Pi desliga em {BATTERY_SHUTDOWN_WAIT_S:.0f} s "
                             f"se a bateria não voltar.")
            elif not self.desligou and agora >= self._desligar_em:
                self.desligou = True
                self._desligar()
            return nivel

        espera = VOZ_COOLDOWN_S.get(chave, VOZ_COOLDOWN_PADRAO)
        if self._ult_fala is None or agora - self._ult_fala >= espera:
            self._falar(chave)
            self._ult_fala = agora
        return nivel

    # ─────────────────────────────────────────
    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._laco, daemon=True,
                                        name="AlarmeBateria")
        self._thread.start()
        log.info("[Alarme] Alarme de bateria ligado.")

    def stop(self):
        self._running = False

    def _laco(self):
        while self._running:
            try:
                self.passo()
            except Exception as e:      # o alarme não pode morrer calado
                log.error(f"[Alarme] Erro no passo: {e}")
            time.sleep(self.intervalo_s)
