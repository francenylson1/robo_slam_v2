#!/usr/bin/env python3
"""
scripts/bancada_fita_c1.py
O C1 de cima ENXERGA a fita refletiva? (Fase 0, 01/12/2026)

Por quê: a ideia dos totens com fita a 1,43 m depende de o C1 marcar a fita no
byte de QUALIDADE (0–63) que vem junto com cada ponto. O serviço recebe esse
número e o descarta (sensors/c1_topo.py, filtrar), e as varreduras gravadas
não o guardam: nunca foi medido. Este script lê o C1 de cima CRU, com a
qualidade, e mostra/grava. Não move o robô e não muda nada no serviço.

USO (na Pi, com o serviço PARADO, porque ele é o dono da porta do C1):
  sudo systemctl stop frota-robo
  sudo bash -c 'set -a; . /etc/frota.conf; set +a; exec .venv/bin/python \
      scripts/bancada_fita_c1.py --rotulo C_2m_0g --segundos 10'
  sudo systemctl start frota-robo

MODOS DE TELA (a gravação é sempre completa):
  sem --janela  a cada ~1 s: qualidade de toda a volta (mín/mediana/máx e as
                mais comuns) e os 10 pontos de MAIOR qualidade (ângulo, mm, q).
                Se a fita se destaca, ela aparece aí sozinha.
  --janela A:B  todos os pontos entre A° e B° (ângulo do próprio C1, horário),
                em ordem: o perfil ao longo do alvo e da parede ao lado
                (serve para ver branco × vermelho na fita com setas).

Ao fim: resumo da janela (ou dos pontos de qualidade mais alta) e o arquivo
data/bancada_fita/AAAAMMDD_HHMMSS_<rotulo>.jsonl, uma volta por linha:
  {"t": s, "rotulo": str, "p": [[centigraus, mm, q], ...]}
"""

import argparse
import json
import os
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from config.settings import LIDAR_BAUDRATE, LIDAR_BUF_MAX_BYTES, LIDAR_TOPO_PORT  # noqa: E402


def na_janela(ang: float, jan) -> bool:
    a, b = jan
    ang %= 360.0
    return (a <= ang <= b) if a <= b else (ang >= a or ang <= b)


def resumo_volta(scan) -> str:
    qs = [q for q, _, d in scan if d > 0]
    if not qs:
        return "volta vazia"
    comuns = ", ".join(f"q{q}×{n}" for q, n in Counter(qs).most_common(4))
    return (f"{len(qs)} pts · q mín {min(qs)} med {statistics.median(qs):.0f} "
            f"máx {max(qs)} · mais comuns: {comuns}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[2])
    ap.add_argument("--rotulo", default="sem_rotulo",
                    help="o que está sendo medido, ex.: C_4m_30g, parede_2m")
    ap.add_argument("--segundos", type=float, default=10.0)
    ap.add_argument("--janela", default="", help="A:B em graus do C1, ex.: 80:110")
    ap.add_argument("--porta", default=LIDAR_TOPO_PORT)
    args = ap.parse_args()

    if not args.porta:
        sys.exit("Sem porta do C1 de cima: rode com /etc/frota.conf carregado (ver USO).")
    jan = None
    if args.janela:
        a, b = (float(x) for x in args.janela.split(":"))
        jan = (a % 360.0, b % 360.0)

    from sensors.safety_bumper import _C1Lidar

    pasta = RAIZ / "data" / "bancada_fita"
    pasta.mkdir(parents=True, exist_ok=True)
    rot = "".join(c if c.isalnum() or c in "-_" else "_" for c in args.rotulo)
    arq = pasta / f"{time.strftime('%Y%m%d_%H%M%S')}_{rot}.jsonl"

    lidar = _C1Lidar(args.porta, baudrate=LIDAR_BAUDRATE)
    lidar.stop()
    lidar.clean_input()
    print(f"C1 de cima em {args.porta[-30:]} · {args.segundos:.0f} s · rótulo {args.rotulo}")
    voltas, janela_pts, fim, ultimo_print = 0, [], None, 0.0
    try:
        with open(arq, "w") as f:
            for scan in lidar.varreduras(LIDAR_BUF_MAX_BYTES):
                agora = time.monotonic()
                if fim is None:
                    fim = agora + args.segundos
                voltas += 1
                f.write(json.dumps({"t": round(time.time(), 3), "rotulo": args.rotulo,
                                    "p": [[int(round((a % 360) * 100)), int(d), int(q)]
                                          for q, a, d in scan if d > 0]}) + "\n")
                if jan:
                    pts = sorted((a % 360, d, q) for q, a, d in scan
                                 if d > 0 and na_janela(a, jan))
                    janela_pts.extend(pts)
                if agora - ultimo_print >= 1.0:
                    ultimo_print = agora
                    print(f"\n[volta {voltas}] {resumo_volta(scan)}")
                    if jan:
                        for a, d, q in pts:
                            print(f"  {a:7.2f}°  {d:6.0f} mm  q{q:2d}  " + "#" * (q // 2))
                    else:
                        top = sorted(((q, a % 360, d) for q, a, d in scan if d > 0),
                                     reverse=True)[:10]
                        for q, a, d in sorted(top, key=lambda x: x[1]):
                            print(f"  {a:7.2f}°  {d:6.0f} mm  q{q:2d}")
                if agora >= fim:
                    break
    except KeyboardInterrupt:
        pass
    finally:
        try:
            lidar.stop()
            lidar.disconnect()
        except Exception:
            pass

    print(f"\n{voltas} voltas gravadas em {arq.relative_to(RAIZ)}")
    if jan and janela_pts:
        qs = [q for _, _, q in janela_pts]
        print(f"Janela {args.janela}: {len(janela_pts)} pontos · q mín {min(qs)} "
              f"med {statistics.median(qs):.0f} máx {max(qs)} · "
              + ", ".join(f"q{q}×{n}" for q, n in sorted(Counter(qs).items())))


if __name__ == "__main__":
    main()
