#!/usr/bin/env python3
"""
scripts/falso_refletor.py
Regra do falso refletor (T3 dos testes do totem, 03/12/2026). Roda no PC.

Em cada volta do C1 de cima:
  1. pontos "de fita": qualidade acima da parede esperada para a distância
     (q >= 40 - 3·d + 8, a mesma régua do analisa_totem.py);
  2. manchas = pontos vizinhos (salto de ângulo <= 2,1° e de distância <= 15 cm);
  3. cada mancha é medida: pontos, LARGURA (corda entre as pontas + um passo
     do C1) e o resíduo do encaixe do contorno do meio octógono (orientação livre).

Regra só pela FORMA (sem saber onde o robô está):
  totem  <=>  largura entre LARG_MIN e LARG_MAX  e  pontos >= 3
              e  (com >= 4 pontos) resíduo do contorno <= RMS_MAX.
A regra completa da operação junta o LUGAR: o centro tem de cair a <= 30 cm de
um totem do mapa, pela pose atual. Aqui só a forma é posta à prova.

Uso:  py scripts/falso_refletor.py ARQ.jsonl [...] [--rotulos T3_ T1_ T2_]
Saída: por tomada, voltas com o totem aceito e voltas com falso aceito
(mancha aceita a mais de 60 cm do totem verdadeiro, que nas tomadas do T3 é a
mancha mais larga perto de onde o totem estava no início).
"""

import argparse
import json
import math
import sys
from collections import OrderedDict

import numpy as np
from scipy.optimize import least_squares

LARG_MIN, LARG_MAX = 0.20, 0.62     # m (meio octógono: 0,34 rasante a 0,48 de frente)
RMS_MAX = 0.025                     # m
PASSO_RAD = math.radians(0.70)      # passo angular do C1 de cima (medido nos dados)
CONTORNO = np.array([(-0.24, 0.0), (-0.24, 0.20), (-0.10, 0.3414),
                     (0.10, 0.3414), (0.24, 0.20), (0.24, 0.0)])


def tomadas(arquivos, prefixos):
    out = OrderedDict()
    for arq in arquivos:
        for linha in open(arq, encoding="utf-8", errors="ignore"):
            try:
                v = json.loads(linha.strip().strip(chr(0)))
            except ValueError:
                continue
            r = v.get("rotulo", "")
            if prefixos and not r.startswith(tuple(prefixos)):
                continue
            out.setdefault(r, []).append(v)
    return out


def manchas(v):
    p = np.array([x for x in v["p"] if x[1] > 0], dtype=float)
    if len(p) == 0:
        return []
    a = np.radians(p[:, 0] / 100.0)
    d = p[:, 1] / 1000.0
    q = p[:, 2]
    alto = q >= 40 - 3 * d + 8
    idx = np.where(alto)[0]
    if len(idx) == 0:
        return []
    ordem = idx[np.argsort(a[idx])]
    grupos, g = [], [ordem[0]]
    for i in ordem[1:]:
        j = g[-1]
        if a[i] - a[j] <= math.radians(2.1) and abs(d[i] - d[j]) <= 0.15:
            g.append(i)
        else:
            grupos.append(g)
            g = [i]
    grupos.append(g)
    # junta o último com o primeiro se cruzam o 0°/360°
    if len(grupos) > 1:
        i, j = grupos[0][0], grupos[-1][-1]
        if (a[i] + 2 * math.pi - a[j]) <= math.radians(2.1) and abs(d[i] - d[j]) <= 0.15:
            grupos[0] = grupos.pop() + grupos[0]
    out = []
    for g in grupos:
        xy = np.c_[d[g] * np.cos(a[g]), -d[g] * np.sin(a[g])]
        dm = float(np.median(d[g]))
        larg = float(np.hypot(*(xy[-1] - xy[0]))) + dm * PASSO_RAD
        out.append({"n": len(g), "d": dm, "ang": math.degrees(math.atan2(-xy[:, 1].mean(), xy[:, 0].mean())) % 360,
                    "larg": larg, "q": float(np.median(q[g])), "xy": xy,
                    "c": xy.mean(axis=0)})
    return out


def rms_contorno(xy):
    """Melhor encaixe do meio octógono (centro e orientação livres), resíduo RMS."""
    c = xy.mean(axis=0)
    psi0 = math.atan2(-c[1], -c[0])          # 'para fora' aponta para o robô
    def res(z):
        cx, cy, psi = z
        cs, sn = math.cos(psi), math.sin(psi)
        dx, dy = xy[:, 0] - cx, xy[:, 1] - cy
        uv = np.c_[dx * sn - dy * cs, dx * cs + dy * sn]
        best = np.full(len(uv), np.inf)
        for p0, p1 in zip(CONTORNO[:-1], CONTORNO[1:]):
            ab = p1 - p0
            t = np.clip(((uv - p0) @ ab) / (ab @ ab), 0, 1)
            best = np.minimum(best, np.hypot(*(uv - (p0 + t[:, None] * ab)).T))
        return best
    z0 = [c[0] - 0.25 * math.cos(psi0), c[1] - 0.25 * math.sin(psi0), psi0]
    r = least_squares(res, z0, loss="soft_l1", f_scale=0.01)
    return float(np.sqrt(np.mean(r.fun ** 2)))


Q_PISO = 32                         # totem a 8 m deu 33–36 (Fase 0)
D_MIN = 0.5                         # m: o totem nunca fica tão perto do C1


def aceita(m):
    if m["d"] < D_MIN or m["n"] < 3 or m["q"] < Q_PISO or not (LARG_MIN <= m["larg"] <= LARG_MAX):
        return False
    # fita contínua: pontos >= 60% dos passos do C1 que cabem na largura
    if m["n"] < 0.6 * m["larg"] / (m["d"] * PASSO_RAD):
        return False
    if m["n"] >= 4 and rms_contorno(m["xy"]) > RMS_MAX:
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("arquivos", nargs="+")
    ap.add_argument("--rotulos", nargs="*", default=["T3_", "T1_", "T2_"])
    a = ap.parse_args()
    tot = {"voltas": 0, "totem_ok": 0, "falsos": 0}
    print("rotulo\tvoltas\ttotem_aceito_%\tvoltas_com_falso\tfalsos: d(m)/larg(cm)/n/q mais comuns")
    for rot, voltas in tomadas(a.arquivos, a.rotulos).items():
        # onde está o totem verdadeiro: mancha mais larga (mediana das primeiras voltas)
        cands = []
        for v in voltas[:20]:
            ms = manchas(v)
            if ms:
                cands.append(max(ms, key=lambda m: m["larg"])["c"])
        if not cands:
            print(f"{rot}\t{len(voltas)}\tsem manchas")
            continue
        c_tot = np.median(np.array(cands), axis=0)
        ok = fal = 0
        exemplos = []
        for v in voltas:
            ms = manchas(v)
            achou = False
            teve_falso = False
            for m in ms:
                perto = np.hypot(*(m["c"] - c_tot)) < 0.6
                if perto:
                    achou = achou or aceita(m)
                elif aceita(m):
                    teve_falso = True
                    exemplos.append((round(m["d"], 1), round(m["larg"] * 100), m["n"], round(m["q"])))
            ok += achou
            fal += teve_falso
        tot["voltas"] += len(voltas)
        tot["totem_ok"] += ok
        tot["falsos"] += fal
        ex = ""
        if exemplos:
            from collections import Counter
            ex = str(Counter(exemplos).most_common(3))
        print(f"{rot}\t{len(voltas)}\t{100 * ok / len(voltas):.1f}\t{fal}\t{ex}")
    print(f"TOTAL\t{tot['voltas']}\t{100 * tot['totem_ok'] / max(1, tot['voltas']):.1f}\t{tot['falsos']}")


if __name__ == "__main__":
    sys.exit(main())
