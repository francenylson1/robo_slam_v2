# Analise 08/12/2026: distancias entre totens pelo meio da face x centro encaixado do meio octogono. Uso: py scripts/centro_totens.py ARQ.jsonl...
import sys, json, math, glob, itertools, numpy as np
sys.path.insert(0, "C:/Users/User/Desktop/robo_slam_v2/scripts")
import falso_refletor as fr
from scipy.optimize import least_squares
def fit(xy):
    c = xy.mean(axis=0); psi0 = math.atan2(-c[1], -c[0])
    def res(z):
        cx, cy, psi = z; cs, sn = math.cos(psi), math.sin(psi)
        dx, dy = xy[:,0]-cx, xy[:,1]-cy
        uv = np.c_[dx*sn-dy*cs, dx*cs+dy*sn]; best = np.full(len(uv), np.inf)
        for p0,p1 in zip(fr.CONTORNO[:-1], fr.CONTORNO[1:]):
            ab=p1-p0; t=np.clip(((uv-p0)@ab)/(ab@ab),0,1)
            best=np.minimum(best,np.hypot(*(uv-(p0+t[:,None]*ab)).T))
        return best
    z0=[c[0]-0.25*math.cos(psi0), c[1]-0.25*math.sin(psi0), psi0]
    r=least_squares(res,z0,loss="soft_l1",f_scale=0.01)
    return r.x
trena={"AB":6.25,"AC":6.30,"BC":9.20}
for arq in sys.argv[1:]:
    V=[json.loads(l.strip().strip(chr(0))) for l in open(arq,encoding="utf-8",errors="ignore") if l.strip()]
    acc={}
    for v in V:
        for m in fr.manchas(v):
            if not fr.aceita(m): continue
            k=round(m["ang"]/8)
            key=next((kk for kk in acc if abs(((m["ang"]-acc[kk]["ang"]+180)%360)-180)<6),None)
            if key is None: key=len(acc); acc[key]={"ang":m["ang"],"face":[],"cen":[],"psi":[]}
            acc[key]["face"].append(m["c"]); cx,cy,psi=fit(m["xy"]); acc[key]["cen"].append((cx,cy)); acc[key]["psi"].append(psi)
    T=[(g["ang"],np.median(g["face"],axis=0),np.median(g["cen"],axis=0),len(g["face"])) for g in acc.values() if len(g["face"])>len(V)*0.3]
    print(arq.split("/")[-1][16:-6], [(round(a),n) for a,_,_,n in T])
    for (a1,f1,c1,_),(a2,f2,c2,_) in itertools.combinations(T,2):
        print(f"   {a1:5.0f}-{a2:5.0f}: face {np.hypot(*(f1-f2)):.2f}  centro {np.hypot(*(c1-c2)):.2f}")
