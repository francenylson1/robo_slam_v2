"""
core/voz_servico.py
Voz tocada pelo PRÓPRIO SERVIÇO (04/12/2026), sem depender da tela do rosto.

Por quê: até aqui só a página do rosto (Chromium) tocava as falas. Com a tela
desligada o robô ficava mudo — em 02–03/12 a bateria do robô 2 acabou duas
vezes sem um aviso. O alarme de bateria fala por aqui.

Como toca (armadilha paga em 22/09/2026): o PipeWire da sessão do usuário
segura a placa USB, e um `aplay` direto dá "dispositivo ocupado". Então:
  - se o PipeWire do usuário está de pé (/run/user/<uid>/pipewire-0), usa
    `pw-play` com XDG_RUNTIME_DIR apontando para ele;
  - senão, `aplay -q` na saída padrão do ALSA.
Sem placa de som USB o robô não tem alto-falante: avisa UMA vez no log.

As frases são os mesmos .wav pré-gerados do rosto (scripts/gerar_vozes.py):
`<chave>_NN.wav`. Sorteia uma variação e não repete a última, como o rosto.
"""

import logging
import os
import random
import shutil
import subprocess

log = logging.getLogger(__name__)

from config.settings import AUDIO_DIR, MOCK_MODE


class VozServico:
    def __init__(self, pasta: str = AUDIO_DIR, tocar_fn=None, sorteio=None):
        self.pasta = os.path.abspath(pasta)
        # tocar_fn(caminho) → injetável no harness; padrão: subprocess.
        self._tocar_fn = tocar_fn or self._tocar_subprocess
        self._sorteio = sorteio or random.Random()
        self._ultima = {}            # chave → último arquivo tocado
        self._avisou_sem_placa = False

    def arquivos(self, chave: str) -> list:
        if not os.path.isdir(self.pasta):
            return []
        pre = f"{chave}_"
        return sorted(n for n in os.listdir(self.pasta)
                      if n.startswith(pre) and n.endswith(".wav")
                      and n[len(pre):-4].isdigit())

    def falar(self, chave: str) -> str | None:
        """Toca uma variação de `chave`. Devolve o arquivo escolhido (ou None).
        Nunca levanta exceção: a voz não pode derrubar o alarme."""
        nomes = self.arquivos(chave)
        if not nomes:
            log.warning(f"[Voz] Sem arquivo para a fala '{chave}' em {self.pasta}.")
            return None
        opcoes = [n for n in nomes if n != self._ultima.get(chave)] or nomes
        nome = self._sorteio.choice(opcoes)
        self._ultima[chave] = nome
        try:
            self._tocar_fn(os.path.join(self.pasta, nome))
        except Exception as e:
            log.warning(f"[Voz] Não tocou {nome}: {e}")
        return nome

    # ─────────────────────────────────────────
    def _tocar_subprocess(self, caminho: str):
        if MOCK_MODE:
            log.info(f"[Voz] (MOCK) tocaria {os.path.basename(caminho)}")
            return
        self._conferir_placa()
        uid = os.getuid()
        run_dir = f"/run/user/{uid}"
        env = dict(os.environ)
        if os.path.exists(os.path.join(run_dir, "pipewire-0")) and shutil.which("pw-play"):
            env["XDG_RUNTIME_DIR"] = run_dir
            cmd = ["pw-play", caminho]
        else:
            cmd = ["aplay", "-q", caminho]
        # Sem esperar: a fala dura segundos e quem chama é o laço do alarme.
        subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        log.info(f"[Voz] Tocando {os.path.basename(caminho)} ({cmd[0]}).")

    def _conferir_placa(self):
        if self._avisou_sem_placa:
            return
        try:
            with open("/proc/asound/cards", encoding="utf-8") as f:
                cartoes = f.read()
        except OSError:
            return
        if "USB" not in cartoes:
            self._avisou_sem_placa = True
            log.warning("[Voz] Nenhuma placa de som USB — o robô não tem "
                        "alto-falante agora (só HDMI). A fala vai para o nada.")
