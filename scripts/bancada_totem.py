#!/usr/bin/env python3
"""
scripts/bancada_totem.py
Modo GRADE dos testes do totem (T1/T2, 02/12/2026). Robô parado, serviço PARADO.

Por quê: o mapa de cobertura tem ~50 pontos × 2 rumos. Reabrir o script a cada
ponto custa tempo e erro. Este fica ligado: o C1 de cima gira o tempo todo e
uma TOMADA só é gravada quando alguém escreve o rótulo no arquivo de comando.
Junto de cada volta vai a inclinação do BNO (pitch/roll do quadro RVC), para
separar o efeito do piso do efeito do totem.

COMANDO (outro terminal, ou ssh):
  echo "T1_p23_frente 10" > data/bancada_fita/cmd.txt   # grava 10 s e pausa
  echo "fim" > data/bancada_fita/cmd.txt                # encerra o script
Cada tomada termina sozinha; o resumo dela vai para a tela e para
data/bancada_fita/estado.json (última tomada) e resumos_<sessão>.jsonl.

USO (na Pi):
  sudo systemctl stop frota-robo
  sudo bash -c 'set -a; . /etc/frota.conf; set +a; exec .venv/bin/python \
      scripts/bancada_totem.py --sessao T1'
  sudo systemctl start frota-robo

Arquivo cru: data/bancada_fita/AAAAMMDD_HHMMSS_<sessao>.jsonl, uma volta por linha:
  {"t": s, "rotulo": str, "pitch": °, "roll": °, "p": [[centigraus, mm, q], ...]}

O "totem ao vivo" é só para a bancada (achar manchas de qualidade alta); o
centro de verdade sai do analisador no PC (scripts/analisa_totem.py).
"""

import argparse
import json
import math
import statistics
import sys
import threading
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from config.settings import (  # noqa: E402
    BNO_UART_BAUD, BNO_UART_PORT, LIDAR_BAUDRATE, LIDAR_BUF_MAX_BYTES, LIDAR_TOPO_PORT,
)


# ─── BNO: só lê pitch/roll/yaw (quadro RVC), sem tocar no resto ───
class LeitorBNO:
    def __init__(self, porta, baud):
        self.yaw = self.pitch = self.roll = None
        self.quadros = 0
        self._amostras = []          # (pitch, roll) desde o último colher()
        self._trava = threading.Lock()
        self._ok = False
        try:
            import serial
            from sensors.bno_reset import ligar_energia
            ligar_energia()          # sem o serviço o GPIO 7 fica solto = BNO sem energia
            time.sleep(0.8)
            self._s = serial.Serial(porta, baud, timeout=0.1)
            self._ok = True
            threading.Thread(target=self._laco, daemon=True).start()
        except Exception as e:
            print(f"[BNO] indisponível: {e}")

    def _laco(self):
        buf = b""
        while True:
            buf += self._s.read(64)
            while len(buf) >= 19:
                i = buf.find(b"\xAA\xAA")
                if i < 0:
                    buf = buf[-1:]
                    break
                if len(buf) - i < 19:
                    buf = buf[i:]
                    break
                q = buf[i:i + 19]
                if (sum(q[2:18]) & 0xFF) == q[18]:
                    s16 = lambda k: int.from_bytes(q[k:k + 2], "little", signed=True) / 100.0
                    with self._trava:
                        self.yaw, self.pitch, self.roll = s16(3), s16(5), s16(7)
                        self.quadros += 1
                        self._amostras.append((self.pitch, self.roll))
                    buf = buf[i + 19:]
                else:
                    buf = buf[i + 2:]

    def colher(self):
        """Média de pitch/roll desde a última chamada (≈ uma volta do C1)."""
        with self._trava:
            a, self._amostras = self._amostras, []
        if not a:
            return None, None
        return (round(statistics.fmean(x for x, _ in a), 2),
                round(statistics.fmean(y for _, y in a), 2))


# ─── manchas de qualidade alta (só para a tela) ───
def manchas(scan, folga=8):
    """Grupos de pontos vizinhos com qualidade acima da de uma parede comum.
    Parede (Fase 0, 01/12): q ≈ 40 − 3·d(m) (35 a 1,5 m … 16 a 8 m); a fita
    fica 15–20 acima. Limite = parede + folga. (Comparar com os vizinhos
    falhou de perto: no 4-1 P o totem ocupava 20 pontos e virou "fundo".)
    Devolve [(ang_med°, dist_min mm, largura cm, n, q_med)] da maior para a menor."""
    pts = sorted((a % 360.0, d, q) for q, a, d in scan if d > 0)
    n = len(pts)
    if n < 30:
        return []
    alto = [q >= 40 - 3 * d / 1000.0 + folga for a, d, q in pts]
    grupos, cur = [], []
    for i in range(n):
        if alto[i] and (not cur or abs(pts[i][1] - pts[cur[-1]][1]) < 150):
            cur.append(i)
        else:
            if len(cur) >= 2:
                grupos.append(cur)
            cur = [i] if alto[i] else []
    if len(cur) >= 2:
        grupos.append(cur)
    out = []
    for g in grupos:
        p0, p1 = pts[g[0]], pts[g[-1]]
        xy = lambda p: (p[1] * math.cos(math.radians(p[0])), p[1] * math.sin(math.radians(p[0])))
        (x0, y0), (x1, y1) = xy(p0), xy(p1)
        larg = math.hypot(x1 - x0, y1 - y0) / 10.0
        out.append((round(statistics.fmean(pts[i][0] for i in g), 2),
                    min(pts[i][1] for i in g), round(larg, 1), len(g),
                    statistics.median(pts[i][2] for i in g)))
    # primeiro as do tamanho de um totem (12–70 cm, a mais de 0,5 m), depois o resto
    return sorted(out, key=lambda m: (not (12 <= m[2] <= 70 and m[1] >= 500), -m[3], m[1]))


def ler_cmd(arq, mt_ant):
    try:
        mt = arq.stat().st_mtime
    except FileNotFoundError:
        return None, mt_ant
    if mt == mt_ant:
        return None, mt_ant
    return arq.read_text().strip(), mt


def main():
    ap = argparse.ArgumentParser(description="modo grade dos testes do totem")
    ap.add_argument("--sessao", default="grade")
    ap.add_argument("--porta", default=LIDAR_TOPO_PORT)
    args = ap.parse_args()
    if not args.porta:
        sys.exit("Sem porta do C1 de cima: rode com /etc/frota.conf carregado (ver USO).")

    from sensors.safety_bumper import _C1Lidar

    pasta = RAIZ / "data" / "bancada_fita"
    pasta.mkdir(parents=True, exist_ok=True)
    ses = "".join(c if c.isalnum() or c in "-_" else "_" for c in args.sessao)
    carimbo = time.strftime('%Y%m%d_%H%M%S')
    arq_cru = pasta / f"{carimbo}_{ses}.jsonl"
    arq_res = pasta / f"resumos_{carimbo}_{ses}.jsonl"
    arq_cmd = pasta / "cmd.txt"
    arq_est = pasta / "estado.json"
    _, mt = ler_cmd(arq_cmd, None)       # comando velho no arquivo não dispara nada

    bno = LeitorBNO(BNO_UART_PORT, BNO_UART_BAUD)
    lidar = _C1Lidar(args.porta, baudrate=LIDAR_BAUDRATE)
    lidar.stop()
    lidar.clean_input()
    print(f"[grade] C1 {args.porta[-30:]} · sessão {ses} · gravando em {arq_cru.name}")
    print(f"[grade] comando: echo 'ROTULO SEGUNDOS' > {arq_cmd}")

    tomada = None        # dict da tomada em curso
    ultimo_print = 0.0
    voltas_tot = 0

    def fechar(tom):
        ms = tom["manchas"]
        vistas = [m for m in ms if m]
        top = [m[0] for m in vistas]
        res = {"rotulo": tom["rotulo"], "inicio": tom["t0"], "voltas": tom["voltas"],
               "com_mancha": len(vistas),
               "pitch": round(statistics.fmean(tom["pitch"]), 2) if tom["pitch"] else None,
               "roll": round(statistics.fmean(tom["roll"]), 2) if tom["roll"] else None}
        if top:
            res.update({"ang": round(statistics.median(m[0] for m in top), 2),
                        "dist_mm": int(statistics.median(m[1] for m in top)),
                        "larg_cm": round(statistics.median(m[2] for m in top), 1),
                        "n": statistics.median(m[3] for m in top),
                        "q": statistics.median(m[4] for m in top),
                        "outras": round(statistics.fmean(len(m) - 1 for m in vistas), 2)})
        with open(arq_res, "a") as f:
            f.write(json.dumps(res) + "\n")
        arq_est.write_text(json.dumps({"estado": "pronto", **res}))
        print(f"\n[PRONTO] {json.dumps(res, ensure_ascii=False)}\n", flush=True)

    try:
        with open(arq_cru, "a") as f:
            arq_est.write_text(json.dumps({"estado": "esperando"}))
            for scan in lidar.varreduras(LIDAR_BUF_MAX_BYTES):
                agora = time.monotonic()
                voltas_tot += 1
                pitch, roll = bno.colher()
                cmd, mt = ler_cmd(arq_cmd, mt)
                if cmd:
                    if cmd.lower() == "fim":
                        break
                    partes = cmd.split()
                    if tomada:
                        fechar(tomada)
                    seg = float(partes[1]) if len(partes) > 1 else 10.0
                    tomada = {"rotulo": partes[0], "fim": agora + seg, "t0": round(time.time(), 1),
                              "voltas": 0, "manchas": [], "pitch": [], "roll": []}
                    arq_est.write_text(json.dumps({"estado": "gravando", "rotulo": partes[0]}))
                    print(f"\n[grava] {partes[0]} por {seg:.0f} s", flush=True)
                ms = manchas(scan)
                if tomada:
                    f.write(json.dumps({"t": round(time.time(), 3), "rotulo": tomada["rotulo"],
                                        "pitch": pitch, "roll": roll,
                                        "p": [[int(round((a % 360) * 100)), int(d), int(q)]
                                              for q, a, d in scan if d > 0]}) + "\n")
                    tomada["voltas"] += 1
                    tomada["manchas"].append(ms)
                    if pitch is not None:
                        tomada["pitch"].append(pitch)
                        tomada["roll"].append(roll)
                    if agora >= tomada["fim"]:
                        f.flush()
                        fechar(tomada)
                        tomada = None
                if agora - ultimo_print >= 1.0:
                    ultimo_print = agora
                    st = f"gravando {tomada['rotulo']}" if tomada else "pausa"
                    inc = f"pitch {pitch:+.2f} roll {roll:+.2f}" if pitch is not None else "BNO sem dado"
                    txt = " | ".join(f"{a:6.1f}° {d/1000:5.2f} m {w:4.1f} cm n{n} q{q:.0f}"
                                     for a, d, w, n, q in ms[:3]) or "nenhuma mancha"
                    print(f"[{st}] {inc} · {txt}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        if tomada:
            fechar(tomada)
        try:
            lidar.stop()
            lidar.disconnect()
        except Exception:
            pass
        arq_est.write_text(json.dumps({"estado": "encerrado"}))
    print(f"[grade] {voltas_tot} voltas · cru em {arq_cru.relative_to(RAIZ)}")


if __name__ == "__main__":
    main()
