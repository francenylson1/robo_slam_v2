#!/usr/bin/env python3
"""
scripts/analisa_totem.py
Analisador dos testes do totem (T1/T2, 02/12/2026). Roda no PC (numpy + scipy).

Entrada: os .jsonl crus do scripts/bancada_totem.py (uma volta por linha, com
rótulo, pitch e roll). Rótulos do T1: "T1_<x>-<y>_<F|P>" = ponto da grade
(metros da parede da porta, metros da parede do totem), F = frente para o fundo
(+x), P = frente para a parede curta (−x). O meio da frente do robô fica no
"+" e o C1 de cima fica FRENTE_C1 atrás.

Sala (trena do professor, 02/12): x ao longo da parede do totem a partir da
parede curta da porta; y para dentro da sala; parede do totem em y = 0;
totem = meio octógono de 5 faces de 20 cm, centro da base em (TOTEM_X, 0).

Para cada tomada:
  1. rumo do robô corrigido pela PAREDE do totem que o próprio C1 vê (reta
     ajustada aos pontos perto de y = 0, longe do totem);
  2. em cada volta, os pontos de qualidade alta (acima da parede esperada
     para a distância) mais perto do totem esperado;
  3. encaixe do contorno do meio octógono nesses pontos → centro do totem
     na sala. Erro = centro medido − (TOTEM_X, 0).
     - "volta": encaixe só com aquela volta, orientação presa à parede
       (como o robô usaria: o mapa sabe para onde o totem aponta);
     - "junto": todas as voltas da tomada juntas, orientação livre (confere
       se o contorno bate).

Uso:  py scripts/analisa_totem.py ARQ.jsonl [ARQ2.jsonl ...] [--json saida.json]
Rótulo repetido: vale a ÚLTIMA tomada (as anteriores foram refeitas na bancada).
"""

import argparse
import json
import math
import statistics
import sys
from collections import OrderedDict

import numpy as np
from scipy.optimize import least_squares

TOTEM_X = 5.99          # m, meio do totem a partir da parede da porta
FRENTE_C1 = 0.354       # m, frente do robô → centro do C1 de cima
SALA = (12.13, 5.94)
# contorno no referencial do totem: u ao longo da parede, v para fora (m)
CONTORNO = np.array([(-0.24, 0.0), (-0.24, 0.20), (-0.10, 0.3414),
                     (0.10, 0.3414), (0.24, 0.20), (0.24, 0.0)])
GAP_TOMADA_S = 3.0


def tomadas(arquivos):
    """{rotulo: [voltas]} — tomadas separadas por pausa > 3 s; vale a última."""
    out = OrderedDict()
    for arq in arquivos:
        ant_t, ant_r, cur = None, None, None
        for linha in open(arq, encoding="utf-8", errors="ignore"):
            try:
                v = json.loads(linha.strip().strip(chr(0)))
            except ValueError:
                continue                    # linha estragada (queda de energia)
            if v["rotulo"] != ant_r or ant_t is None or v["t"] - ant_t > GAP_TOMADA_S:
                cur = []
                out.pop(v["rotulo"], None)
                out[v["rotulo"]] = cur
            cur.append(v)
            ant_t, ant_r = v["t"], v["rotulo"]
    return out


def pose_nominal(rot):
    """(x_c1, y_c1, rumo_rad) do C1 pela trena, ou None se não é ponto da grade."""
    try:
        partes = rot.split("_")          # T1_<x>-<y>_<F|P>  ou  T2_<x>-<y>_F_vN
        xy, lado = partes[1], partes[2]
        gx, gy = (float(s) for s in xy.split("-"))
    except (ValueError, IndexError):
        return None
    if lado == "F":
        return gx - FRENTE_C1, gy, 0.0
    if lado == "P":
        return gx + FRENTE_C1, gy, math.pi
    return None


def volta_xyq(v):
    p = np.array(v["p"], dtype=float)
    p = p[p[:, 1] > 0]
    a = np.radians(p[:, 0] / 100.0)
    d = p[:, 1] / 1000.0
    # C1 gira no sentido horário, 0° = frente: x frente, y esquerda
    return np.c_[d * np.cos(a), -d * np.sin(a)], d, p[:, 2]


def para_sala(xy, pose):
    x0, y0, h = pose
    c, s = math.cos(h), math.sin(h)
    return np.c_[x0 + c * xy[:, 0] - s * xy[:, 1], y0 + s * xy[:, 0] + c * xy[:, 1]]


def corrige_rumo(voltas, pose):
    """Ajusta rumo e y do C1 pela parede do totem (y = 0) vista pelo C1."""
    pts = []
    for v in voltas[::5]:
        xy, d, q = volta_xyq(v)
        pts.append(para_sala(xy, pose))
    P = np.vstack(pts)
    sel = (np.abs(P[:, 1]) < 0.25) & (np.abs(P[:, 0] - TOTEM_X) > 0.45)
    sel &= np.hypot(P[:, 0] - pose[0], P[:, 1] - pose[1]) < 6.0
    if sel.sum() < 30:
        return pose, None
    W = P[sel]
    for _ in range(4):                      # reta robusta: corta o que foge > 3 cm
        A = np.c_[W[:, 0], np.ones(len(W))]
        m, b = np.linalg.lstsq(A, W[:, 1], rcond=None)[0]
        r = W[:, 1] - (m * W[:, 0] + b)
        keep = np.abs(r) < max(0.03, 2.5 * np.std(r))
        if keep.sum() < 20:
            break
        W = W[keep]
    ang = math.atan(m)                      # a parede deveria ser horizontal
    x0, y0, h = pose
    # gira em torno do C1 para a parede ficar com inclinação 0
    h2 = h - ang
    pose2 = (x0, y0, h2)
    # depois de girar, onde a parede cai? (y medido da parede = erro de y do C1)
    P2 = np.vstack([para_sala(volta_xyq(v)[0], pose2) for v in voltas[::5]])
    s2 = (np.abs(P2[:, 1]) < 0.12) & (np.abs(P2[:, 0] - TOTEM_X) > 0.45)
    s2 &= np.hypot(P2[:, 0] - x0, P2[:, 1] - y0) < 6.0
    off = float(np.median(P2[s2, 1])) if s2.sum() > 20 else 0.0
    return pose2, {"rumo_corr_deg": round(math.degrees(-ang), 2),
                   "parede_y_cm": round(off * 100, 1), "n_parede": int(s2.sum())}


def dist_contorno(pts_uv):
    """Distância de cada ponto ao contorno (polilinha), no referencial do totem."""
    best = np.full(len(pts_uv), np.inf)
    for a, b in zip(CONTORNO[:-1], CONTORNO[1:]):
        ab = b - a
        t = np.clip(((pts_uv - a) @ ab) / (ab @ ab), 0, 1)
        proj = a + t[:, None] * ab
        best = np.minimum(best, np.hypot(*(pts_uv - proj).T))
    return best


def em_uv(P, cx, cy, psi):
    """sala → referencial do totem (u ao longo, v para fora); psi = rumo do 'para fora'."""
    c, s = math.cos(psi), math.sin(psi)
    dx, dy = P[:, 0] - cx, P[:, 1] - cy
    # para fora = (c, s); ao longo = (s, -c)
    return np.c_[dx * s - dy * c, dx * c + dy * s]


def encaixa(P, c0, psi0, livre_psi):
    def res(z):
        cx, cy = z[0], z[1]
        psi = z[2] if livre_psi else psi0
        return dist_contorno(em_uv(P, cx, cy, psi))
    z0 = [c0[0], c0[1]] + ([psi0] if livre_psi else [])
    r = least_squares(res, z0, loss="soft_l1", f_scale=0.01)
    psi = r.x[2] if livre_psi else psi0
    return r.x[0], r.x[1], psi, float(np.sqrt(np.mean(r.fun ** 2)))


def pontos_totem(v, pose):
    """Pontos de qualidade alta da volta, no grupo mais perto do totem esperado."""
    xy, d, q = volta_xyq(v)
    alto = q >= 40 - 3 * d + 8
    if alto.sum() < 2:
        return None, None
    P = para_sala(xy[alto], pose)
    perto = np.hypot(P[:, 0] - TOTEM_X, P[:, 1] - 0.17) < 0.45
    if perto.sum() < 2:
        return None, None
    return P[perto], q[alto][perto]


def analisa(rot, voltas):
    pose0 = pose_nominal(rot)
    if pose0 is None:
        return None
    pose, parede = corrige_rumo(voltas, pose0)
    psi_parede = math.pi / 2               # o totem aponta para +y (para dentro da sala)
    centros, qs, ns, todos = [], [], [], []
    for v in voltas:
        P, q = pontos_totem(v, pose)
        if P is None:
            continue
        qs.append(float(np.median(q)))
        ns.append(len(P))
        todos.append(P)
        if len(P) >= 2:
            cx, cy, _, rms = encaixa(P, (TOTEM_X, 0.0), psi_parede, False)
            centros.append((cx, cy))
    d_true = math.hypot(TOTEM_X - pose0[0], pose0[1])
    ang_norm = math.degrees(math.atan2(abs(pose0[0] - TOTEM_X), pose0[1]))
    pr = [v["pitch"] for v in voltas if v.get("pitch") is not None]
    rr = [v["roll"] for v in voltas if v.get("roll") is not None]
    out = {"rotulo": rot, "voltas": len(voltas), "vistas": len(centros),
           "pct": round(100 * len(centros) / len(voltas), 1),
           "x_c1": round(pose0[0], 3), "y_c1": round(pose0[1], 3),
           "dist_centro_m": round(d_true, 2), "ang_normal_deg": round(ang_norm, 1),
           "pitch": round(statistics.fmean(pr), 2) if pr else None,
           "roll": round(statistics.fmean(rr), 2) if rr else None,
           **(parede or {})}
    if centros:
        C = np.array(centros)
        med = np.median(C, axis=0)
        out.update({"q": round(statistics.median(qs), 1), "n": statistics.median(ns),
                    "ex_cm": round((med[0] - TOTEM_X) * 100, 1),
                    "ey_cm": round(med[1] * 100, 1),
                    "erro_cm": round(math.hypot(med[0] - TOTEM_X, med[1]) * 100, 1),
                    "dp_volta_cm": round(float(np.hypot(*C.std(axis=0))) * 100, 1)})
        P = np.vstack(todos)
        cx, cy, psi, rms = encaixa(P, (TOTEM_X, 0.0), psi_parede, True)
        out.update({"junto_ex_cm": round((cx - TOTEM_X) * 100, 1),
                    "junto_ey_cm": round(cy * 100, 1),
                    "junto_giro_deg": round(math.degrees(psi - psi_parede), 1),
                    "junto_rms_cm": round(rms * 100, 1)})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("arquivos", nargs="+")
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    res = []
    for rot, voltas in tomadas(a.arquivos).items():
        r = analisa(rot, voltas)
        if r:
            res.append(r)
    cols = ["rotulo", "dist_centro_m", "ang_normal_deg", "pct", "q", "n", "ex_cm", "ey_cm",
            "erro_cm", "dp_volta_cm", "junto_giro_deg", "junto_rms_cm", "rumo_corr_deg",
            "parede_y_cm", "pitch", "roll"]
    print("\t".join(cols))
    for r in res:
        print("\t".join(str(r.get(c, "")) for c in cols))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    sys.exit(main())
